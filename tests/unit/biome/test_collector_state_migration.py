"""Upgrade external Screen Time payloads without changing delivery state."""

import sqlite3
from datetime import UTC, datetime, timedelta

import pytest

from personal_data_platform.biome.collector_state import CollectorState
from personal_data_platform.biome.raw import ScreenTimeRawIdentity, gzip_raw_bytes, sha256_hex

NOW = datetime(2026, 11, 2, tzinfo=UTC)
SOURCE = "iphone_screen_time"


@pytest.fixture
def database(tmp_path):
    path = tmp_path / "collector.db"
    path.with_suffix(".payloads").mkdir(mode=0o700)
    with sqlite3.connect(path) as db:
        db.executescript("""
            CREATE TABLE file_state (
                snapshot_key TEXT PRIMARY KEY, segment_key TEXT NOT NULL,
                device_key TEXT NOT NULL, content_sha256 TEXT NOT NULL,
                observed_at TEXT NOT NULL, parser_version TEXT,
                status TEXT NOT NULL CHECK (status IN ('pending', 'sent')), payload_path TEXT
            );
            CREATE INDEX file_state_segment ON file_state(segment_key, observed_at);
            CREATE TABLE event_reference (
                segment_key TEXT NOT NULL, event_key TEXT NOT NULL,
                PRIMARY KEY (segment_key, event_key)
            );
            PRAGMA user_version = 1;
        """)
        db.execute("INSERT INTO event_reference VALUES (?, 'existing')", ("b" * 64,))
    return path


def add_snapshot(database, body, *, status, segment="b" * 64, parser="v1", external=True):
    with sqlite3.connect(database) as db:
        count = db.execute("SELECT count(*) FROM file_state").fetchone()[0]
        observed = NOW + timedelta(seconds=count)
        identity = ScreenTimeRawIdentity(
            SOURCE, "a" * 64, "app-in-focus", segment, observed, sha256_hex(body)
        )
        path = database.with_suffix(".payloads") / (
            sha256_hex(identity.object_key.encode()) + ".segb.gz"
        )
        if external:
            path.write_bytes(gzip_raw_bytes(body))
        db.execute(
            "INSERT INTO file_state VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (
                identity.object_key,
                segment,
                identity.device_key,
                identity.sha256,
                observed.isoformat(),
                parser,
                status,
                str(path) if external else None,
            ),
        )
    return identity, path


def test_external_payloads_import_once_without_losing_order_or_parser_pins(database):
    sent, sent_path = add_snapshot(database, b"ack", status="sent")
    first, first_path = add_snapshot(database, b"first", status="pending")
    second, second_path = add_snapshot(database, b"second", status="pending", parser=None)
    unknown = first_path.parent / "orphan.segb.gz"
    unknown.write_bytes(b"unknown")
    state = CollectorState(database, source_id=SOURCE)
    assert unknown.read_bytes() == b"unknown"
    for path in (sent_path, first_path, second_path):
        path.unlink()  # The migrated database must work by itself.
    state = CollectorState(database, source_id=SOURCE)
    assert [(p.identity, p.parser_version, p.compressed_payload) for p in state.pending()] == [
        (first, "v1", gzip_raw_bytes(b"first")),
        (second, None, gzip_raw_bytes(b"second")),
    ]
    with state._connect() as db:
        assert db.execute("PRAGMA user_version").fetchone() == (1,)
        assert db.execute("SELECT * FROM event_reference").fetchall() == [("b" * 64, "existing")]
        assert db.execute(
            "SELECT snapshot_key, compressed_payload FROM file_state WHERE status = 'sent'"
        ).fetchall() == [(sent.object_key, gzip_raw_bytes(b"ack"))]
    state.mark_loaded(first.object_key, event_keys=["first"])
    assert [p.identity for p in state.pending()] == [second]


@pytest.mark.parametrize("interrupted_cleanup", [False, True])
def test_rescan_backfills_only_matching_sent_raw_without_requeue(database, interrupted_cleanup):
    sent, path = add_snapshot(database, b"ack", status="sent", external=interrupted_cleanup)
    if interrupted_cleanup:
        path.unlink()
    other, _ = add_snapshot(database, b"old", status="sent", segment="c" * 64, external=False)
    state = CollectorState(database, source_id=SOURCE)
    args = dict(
        device_key=sent.device_key, stream=sent.stream, observed_at=NOW, parser_version="v1"
    )
    assert state.prepare(**args, segment_key=sent.segment_key, raw_bytes=b"ack") is None
    changed = state.prepare(**args, segment_key=other.segment_key, raw_bytes=b"changed")
    assert [p.identity for p in state.pending()] == [changed.identity]
    with state._connect() as db:
        assert db.execute(
            "SELECT snapshot_key, compressed_payload FROM file_state WHERE status='sent' "
            "ORDER BY observed_at"
        ).fetchall() == [(sent.object_key, gzip_raw_bytes(b"ack")), (other.object_key, None)]
        assert db.execute("SELECT * FROM event_reference").fetchall() == [("b" * 64, "existing")]


@pytest.mark.parametrize("failure", ["missing", "corrupt", "hash"])
def test_unreadable_pending_rolls_back_entire_migration_and_can_retry(database, failure):
    first, first_path = add_snapshot(database, b"first", status="pending")
    second, path = add_snapshot(database, b"second", status="pending")
    if failure == "missing":
        path.unlink()
    else:
        path.write_bytes(b"bad" if failure == "corrupt" else gzip_raw_bytes(b"bad"))
    with pytest.raises(RuntimeError, match="payload"):
        CollectorState(database, source_id=SOURCE)
    with sqlite3.connect(database) as db:
        assert db.execute(
            "SELECT payload_path FROM file_state ORDER BY observed_at"
        ).fetchall() == [(str(first_path),), (str(path),)]
        assert db.execute("PRAGMA user_version").fetchone() == (1,)
    path.write_bytes(gzip_raw_bytes(b"second"))
    state = CollectorState(database, source_id=SOURCE)
    assert [p.identity for p in state.pending()] == [first, second]


def test_migration_rejects_other_source_without_changing_database(database):
    _, path = add_snapshot(database, b"first", status="pending")
    with pytest.raises(ValueError, match="object key"):
        CollectorState(database, source_id="mac_screen_time")
    with sqlite3.connect(database) as db:
        assert db.execute("SELECT payload_path FROM file_state").fetchall() == [(str(path),)]


def test_migration_does_not_drop_unrecognized_columns(database):
    add_snapshot(database, b"first", status="pending")
    with sqlite3.connect(database) as db:
        db.execute("ALTER TABLE file_state ADD COLUMN extra TEXT DEFAULT 'preserve'")
    with pytest.raises(RuntimeError, match="schema"):
        CollectorState(database, source_id=SOURCE)
    with sqlite3.connect(database) as db:
        assert db.execute("SELECT extra FROM file_state").fetchall() == [("preserve",)]
