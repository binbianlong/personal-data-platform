"""Store pending Screen Time snapshots and the latest acknowledged Raw per segment."""

from __future__ import annotations

import fcntl
import gzip
import os
import sqlite3
import zlib
from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path

from .raw import (
    ScreenTimeRawIdentity,
    format_observed_at,
    gzip_raw_bytes,
    parse_raw_object_key,
    sha256_hex,
)

_SCHEMA = """
CREATE TABLE IF NOT EXISTS file_state (
    snapshot_key TEXT PRIMARY KEY,
    segment_key TEXT NOT NULL,
    device_key TEXT NOT NULL,
    content_sha256 TEXT NOT NULL,
    observed_at TEXT NOT NULL,
    parser_version TEXT,
    status TEXT NOT NULL CHECK (status IN ('pending', 'sent')),
    compressed_payload BLOB CHECK (
        typeof(compressed_payload) = 'blob' OR (status = 'sent' AND compressed_payload IS NULL)
    )
);
CREATE INDEX IF NOT EXISTS file_state_segment ON file_state(segment_key, observed_at);
CREATE TABLE IF NOT EXISTS event_reference (
    segment_key TEXT NOT NULL,
    event_key TEXT NOT NULL,
    PRIMARY KEY (segment_key, event_key)
);
"""


@dataclass(frozen=True, slots=True)
class PendingObservation:
    identity: ScreenTimeRawIdentity
    compressed_payload: bytes
    created: bool = False
    parser_version: str | None = None


class CollectorState:
    """Keep all pending snapshots and only the latest sent snapshot per segment."""

    def __init__(self, path: Path, *, source_id: str) -> None:
        self.source_id = source_id
        self.path = path.resolve()
        self.path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        self.path.touch(mode=0o600, exist_ok=True)
        self.path.chmod(0o600)
        with self._connect() as connection:
            tables = {
                r[0]
                for r in connection.execute("SELECT name FROM sqlite_master WHERE type='table'")
            }
            if tables and tables != {"file_state", "event_reference"}:
                raise RuntimeError(
                    "collector SQLite requires explicit migration; existing state retained"
                )
            columns = {r[1] for r in connection.execute("PRAGMA table_info(file_state)")}
            if "payload_path" in columns:
                self._migrate_external_payloads(connection)
            else:
                connection.executescript(_SCHEMA)

    def _migrate_external_payloads(self, connection: sqlite3.Connection) -> None:
        """Import the previous collector's files atomically. Leave its files intact."""
        # user_version tracks warehouse bootstrap, not the local storage format.
        with self.lock(), connection:
            connection.executescript(f"""
                BEGIN IMMEDIATE;
                ALTER TABLE file_state RENAME TO external_file_state;
                DROP INDEX IF EXISTS file_state_segment;
                {_SCHEMA}
            """)
            connection.row_factory = sqlite3.Row
            rows = connection.execute("SELECT * FROM external_file_state")
            expected = [r[1] for r in connection.execute("PRAGMA table_info(file_state)")]
            if [col[0] for col in rows.description] != [*expected[:-1], "payload_path"]:
                raise RuntimeError("unexpected collector schema; existing state retained")
            for row in rows:
                identity = self._identity_from_row(row)
                compressed = _read_external_payload(
                    row["payload_path"], row["status"], identity.sha256
                )
                connection.execute(
                    "INSERT INTO file_state VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                    (*row[:-1], compressed),
                )
            connection.execute("DROP TABLE external_file_state")

    @contextmanager
    def lock(self) -> Iterator[None]:
        """Serialize collection and drain across processes sharing this source state."""
        fd = os.open(self.path.with_suffix(".lock"), os.O_CREAT | os.O_RDWR, 0o600)
        try:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError as error:
                raise RuntimeError("Screen Time collector already running") from error
            yield
        finally:
            os.close(fd)

    def prepare(
        self,
        *,
        device_key: str,
        stream: str,
        segment_key: str,
        raw_bytes: bytes,
        observed_at: datetime,
        parser_version: str | None = None,
    ) -> PendingObservation | None:
        format_observed_at(observed_at)
        digest = sha256_hex(raw_bytes)
        with self._connect() as connection:
            connection.row_factory = sqlite3.Row
            connection.execute("BEGIN IMMEDIATE")
            latest = connection.execute(
                "SELECT snapshot_key, content_sha256, status, parser_version, "
                "compressed_payload IS NULL AS missing_payload FROM file_state WHERE segment_key = ? "
                "ORDER BY observed_at DESC, snapshot_key DESC LIMIT 1",
                (segment_key,),
            ).fetchone()
            if latest is not None and latest["content_sha256"] == digest:
                key = latest["snapshot_key"]
                if latest["status"] == "pending":
                    row = connection.execute(
                        "SELECT * FROM file_state WHERE snapshot_key = ?", (key,)
                    ).fetchone()
                    return self._pending_from_row(row)
                if latest["missing_payload"]:
                    # A pre-migration ACK already delivered these exact bytes.
                    connection.execute(
                        "UPDATE file_state SET compressed_payload = ? WHERE snapshot_key = ?",
                        (gzip_raw_bytes(raw_bytes), key),
                    )
                if latest["parser_version"] == parser_version:
                    return None
            effective = observed_at.astimezone(UTC)
            previous = connection.execute("SELECT max(observed_at) FROM file_state").fetchone()[0]
            if previous is not None and effective <= datetime.fromisoformat(previous):
                effective = datetime.fromisoformat(previous) + timedelta(microseconds=1)
            identity = ScreenTimeRawIdentity(
                self.source_id, device_key, stream, segment_key, effective, digest
            )
            compressed = gzip_raw_bytes(raw_bytes)
            connection.execute(
                "INSERT INTO file_state VALUES (?, ?, ?, ?, ?, NULL, 'pending', ?)",
                (
                    identity.object_key,
                    segment_key,
                    device_key,
                    digest,
                    effective.isoformat(),
                    compressed,
                ),
            )
            connection.commit()
        return PendingObservation(identity, compressed, created=True)

    def pending(self, *, stream: str | None = None) -> list[PendingObservation]:
        with self._connect() as connection:
            connection.row_factory = sqlite3.Row
            rows = connection.execute(
                "SELECT * FROM file_state WHERE status = 'pending' ORDER BY observed_at, snapshot_key"
            ).fetchall()
        values = [self._pending_from_row(row) for row in rows]
        return [value for value in values if stream is None or value.identity.stream == stream]

    def _identity_from_row(self, row: sqlite3.Row) -> ScreenTimeRawIdentity:
        observed_at = datetime.fromisoformat(row["observed_at"])
        raw = parse_raw_object_key(
            row["snapshot_key"],
            source_id=self.source_id,
            storage_created_at=observed_at,
            storage_generation=1,
        )
        if (raw.logical_key, raw.subject_key, raw.sha256, raw.observed_at) != (
            row["segment_key"],
            row["device_key"],
            row["content_sha256"],
            observed_at,
        ):
            raise RuntimeError("collector state contains an inconsistent snapshot key")
        return ScreenTimeRawIdentity(
            self.source_id,
            raw.subject_key,
            raw.stream,
            raw.logical_key,
            raw.observed_at,
            raw.sha256,
        )

    def _pending_from_row(self, row: sqlite3.Row) -> PendingObservation:
        identity = self._identity_from_row(row)
        compressed = _verify_payload(row["compressed_payload"], identity.sha256)
        return PendingObservation(identity, compressed, parser_version=row["parser_version"])

    def pin_parser(self, snapshot_key: str, parser_version: str) -> None:
        with self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            row = connection.execute(
                "SELECT parser_version FROM file_state WHERE snapshot_key = ? AND status = 'pending'",
                (snapshot_key,),
            ).fetchone()
            if row is None:
                raise RuntimeError("pending snapshot not found")
            if row[0] is not None and row[0] != parser_version:
                raise RuntimeError("pending parser version requires compatible replay")
            connection.execute(
                "UPDATE file_state SET parser_version = ? WHERE snapshot_key = ?",
                (parser_version, snapshot_key),
            )

    def invalidated_event_keys(self, snapshot_key: str, event_keys: Sequence[str]) -> list[str]:
        """Only a same-content parser correction supplies negative evidence."""
        with self._connect() as connection:
            current = connection.execute(
                "SELECT segment_key, content_sha256, parser_version FROM file_state WHERE snapshot_key = ? AND status = 'pending'",
                (snapshot_key,),
            ).fetchone()
            if current is None or current[2] is None:
                raise RuntimeError("pending parser must be pinned")
            segment, digest, parser = current
            previous = connection.execute(
                "SELECT content_sha256, parser_version FROM file_state WHERE segment_key = ? AND status = 'sent'",
                (segment,),
            ).fetchone()
            if (
                previous is None
                or previous[0] != digest
                or previous[1] is None
                or previous[1] == parser
            ):
                return []
            unshared = connection.execute(
                "SELECT event_key FROM event_reference r WHERE segment_key = ? AND NOT EXISTS "
                "(SELECT 1 FROM event_reference other WHERE other.event_key = r.event_key AND other.segment_key <> r.segment_key) ORDER BY event_key",
                (segment,),
            ).fetchall()
        adopted = set(event_keys)
        return [key for (key,) in unshared if key not in adopted]

    def mark_loaded(self, snapshot_key: str, *, event_keys: Sequence[str]) -> None:
        """Atomically ACK and adopt references after the remote commit is confirmed."""
        with self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            oldest = connection.execute(
                "SELECT snapshot_key, segment_key, parser_version FROM file_state WHERE status = 'pending' ORDER BY observed_at, snapshot_key LIMIT 1"
            ).fetchone()
            if oldest is None or oldest[0] != snapshot_key:
                raise RuntimeError("only the oldest pending snapshot may be acknowledged")
            if oldest[2] is None:
                raise RuntimeError("pending parser must be pinned")
            segment = oldest[1]
            connection.execute("DELETE FROM event_reference WHERE segment_key = ?", (segment,))
            connection.executemany(
                "INSERT INTO event_reference VALUES (?, ?)",
                [(segment, key) for key in sorted(set(event_keys))],
            )
            connection.execute(
                "DELETE FROM file_state WHERE segment_key = ? AND status = 'sent'", (segment,)
            )
            connection.execute(
                "UPDATE file_state SET status = 'sent' WHERE snapshot_key = ?", (snapshot_key,)
            )
            connection.commit()

    def _connect(self) -> sqlite3.Connection:
        connection = sqlite3.connect(self.path, timeout=30)
        connection.execute("PRAGMA busy_timeout = 30000")
        connection.execute("PRAGMA synchronous = FULL")
        return connection


def _read_external_payload(path: str | None, status: str, digest: str) -> bytes | None:
    if path is not None:
        try:
            return _verify_payload(Path(path).read_bytes(), digest)
        except FileNotFoundError:
            # Previous versions could stop between unlink and clearing the sent path.
            pass
    if status == "sent":
        return None
    raise RuntimeError("pending payload unavailable")


def _verify_payload(compressed: object, digest: str) -> bytes:
    if not isinstance(compressed, bytes):
        raise RuntimeError("collector payload unavailable")
    try:
        payload = gzip.decompress(compressed)
    except (OSError, EOFError, ValueError, zlib.error) as error:
        raise RuntimeError("collector payload corrupt") from error
    if sha256_hex(payload) != digest:
        raise RuntimeError("collector payload hash mismatch")
    return compressed
