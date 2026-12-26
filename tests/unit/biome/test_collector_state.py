import gzip
import sqlite3
from datetime import UTC, datetime

import pytest

from personal_data_platform.biome.collector_state import CollectorState

NOW = datetime(2026, 8, 27, 1, 2, 3, 123456, tzinfo=UTC)


def prepare(state, body=b"a", *, segment="b" * 64, parser="v1"):
    return state.prepare(
        device_key="a" * 64,
        stream="app-in-focus",
        segment_key=segment,
        raw_bytes=body,
        observed_at=NOW,
        parser_version=parser,
    )


def ack(state, pending, keys=("event",)):
    state.pin_parser(pending.identity.object_key, "v1")
    state.mark_loaded(pending.identity.object_key, event_keys=keys)


def test_private_sqlite_retains_compressed_raw_across_ack_and_restart(tmp_path):
    state = CollectorState(tmp_path / "private" / "collector.db", source_id="iphone_screen_time")
    pending = prepare(state)
    assert state.path.stat().st_mode & 0o777 == 0o600
    assert state.path.parent.stat().st_mode & 0o777 == 0o700
    assert not state.path.with_suffix(".payloads").exists()
    with state._connect() as db:
        assert {r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")} == {
            "file_state",
            "event_reference",
        }
        assert db.execute(
            "SELECT observed_at, status, compressed_payload FROM file_state"
        ).fetchone() == (NOW.isoformat(), "pending", pending.compressed_payload)
    ack(state, pending)
    state = CollectorState(state.path, source_id=state.source_id)
    assert state.pending() == []
    with state._connect() as db:
        status, compressed = db.execute(
            "SELECT status, compressed_payload FROM file_state"
        ).fetchone()
        assert status == "sent"
        assert gzip.decompress(compressed) == b"a"
        assert db.execute("SELECT * FROM event_reference").fetchall() == [("b" * 64, "event")]


def test_restart_consecutive_duplicate_and_a_b_a(tmp_path):
    path = tmp_path / "state.db"
    state = CollectorState(path, source_id="iphone_screen_time")
    first = prepare(state)
    state = CollectorState(path, source_id="iphone_screen_time")
    assert prepare(state).identity == first.identity
    ack(state, first)
    assert prepare(state) is None
    second = prepare(state, b"b")
    third = prepare(state, b"a")
    assert third.identity != first.identity
    ack(state, second)
    assert [p.identity for p in state.pending()] == [third.identity]
    with state._connect() as db:
        assert db.execute(
            "SELECT status, compressed_payload FROM file_state ORDER BY observed_at"
        ).fetchall() == [("sent", second.compressed_payload), ("pending", third.compressed_payload)]
    ack(state, third)
    with state._connect() as db:
        assert db.execute("SELECT snapshot_key, compressed_payload FROM file_state").fetchall() == [
            (third.identity.object_key, third.compressed_payload)
        ]


def test_parser_correction_requires_same_content_and_unshared_reference(tmp_path):
    state = CollectorState(tmp_path / "state.db", source_id="iphone_screen_time")
    first = prepare(state)
    ack(state, first, ("shared", "removed"))
    other = prepare(state, segment="c" * 64)
    ack(state, other, ("shared",))
    correction = prepare(state, parser="v2")
    state.pin_parser(correction.identity.object_key, "v2")
    assert state.invalidated_event_keys(correction.identity.object_key, ()) == ["removed"]
    state.mark_loaded(correction.identity.object_key, event_keys=())
    changed = prepare(state, b"different", segment="c" * 64, parser="v2")
    state.pin_parser(changed.identity.object_key, "v2")
    assert state.invalidated_event_keys(changed.identity.object_key, ()) == []


@pytest.mark.parametrize(
    ("broken", "reason"),
    [
        (gzip.compress(b"wrong content"), "hash"),
        (b"\x1f\x8b\x08\x00\x00\x00\x00\x00\x02\xff\x07" + b"\x00" * 8, "corrupt"),
    ],
)
def test_corrupt_pending_stops_and_keeps_bytes(tmp_path, broken, reason):
    state = CollectorState(tmp_path / "state.db", source_id="iphone_screen_time")
    pending = prepare(state)
    with state._connect() as db:
        db.execute("UPDATE file_state SET compressed_payload = ?", (broken,))
    with pytest.raises(RuntimeError, match=reason):
        state.pending()
    with state._connect() as db:
        assert db.execute(
            "SELECT snapshot_key, status, compressed_payload FROM file_state"
        ).fetchone() == (pending.identity.object_key, "pending", broken)


def test_pin_cannot_change_on_uncertain_retry_and_ack_is_ordered(tmp_path):
    state = CollectorState(tmp_path / "state.db", source_id="iphone_screen_time")
    first = prepare(state)
    second = prepare(state, b"b")
    state.pin_parser(first.identity.object_key, "v1")
    with pytest.raises(RuntimeError, match="parser"):
        state.pin_parser(first.identity.object_key, "v2")
    with pytest.raises(RuntimeError, match="oldest"):
        ack(state, second)
    assert len(state.pending()) == 2


def test_legacy_database_is_rejected_without_mutation(tmp_path):
    path = tmp_path / "state.db"
    with sqlite3.connect(path) as db:
        db.execute("CREATE TABLE segment_observation (payload BLOB)")
        db.execute("INSERT INTO segment_observation VALUES (X'01')")
    with pytest.raises(RuntimeError, match="migration"):
        CollectorState(path, source_id="iphone_screen_time")
    with sqlite3.connect(path) as db:
        assert db.execute("SELECT * FROM segment_observation").fetchall() == [(b"\x01",)]


def test_source_lock_contention_and_release(tmp_path):
    first = CollectorState(tmp_path / "state.db", source_id="iphone_screen_time")
    second = CollectorState(first.path, source_id="iphone_screen_time")
    with first.lock():
        with pytest.raises(RuntimeError, match="collector"):
            with second.lock():
                pytest.fail("must not enter")
    with second.lock():
        pass


def test_failed_insert_leaves_no_partial_snapshot_or_external_file(tmp_path):
    state = CollectorState(tmp_path / "state.db", source_id="iphone_screen_time")
    with state._connect() as db:
        db.execute(
            "CREATE TRIGGER fail_pending BEFORE INSERT ON file_state BEGIN SELECT RAISE(ABORT, 'pending commit failed'); END"
        )
    with pytest.raises(sqlite3.IntegrityError, match="pending commit failed"):
        prepare(state)
    state = CollectorState(state.path, source_id=state.source_id)
    assert state.pending() == []
    assert not state.path.with_suffix(".payloads").exists()
    with state._connect() as db:
        assert db.execute("SELECT count(*) FROM file_state").fetchone() == (0,)
        assert db.execute("SELECT count(*) FROM event_reference").fetchone() == (0,)


def test_ack_reference_failure_rolls_back_and_retains_pending_payload(tmp_path):
    state = CollectorState(tmp_path / "state.db", source_id="iphone_screen_time")
    pending = prepare(state)
    with state._connect() as db:
        db.execute(
            "CREATE TRIGGER fail_reference BEFORE INSERT ON event_reference BEGIN SELECT RAISE(ABORT, 'reference commit failed'); END"
        )
    with pytest.raises(sqlite3.IntegrityError, match="reference commit failed"):
        ack(state, pending)
    assert state.pending()[0].compressed_payload == pending.compressed_payload
    with state._connect() as db:
        assert db.execute("SELECT status FROM file_state").fetchone() == ("pending",)
        assert db.execute("SELECT count(*) FROM event_reference").fetchone() == (0,)


def test_failed_ack_keeps_previous_raw_and_refs_until_replacement_succeeds(tmp_path):
    state = CollectorState(tmp_path / "state.db", source_id="iphone_screen_time")
    first = prepare(state)
    ack(state, first, ("first",))
    second = prepare(state, b"changed")
    with state._connect() as db:
        db.execute(
            "CREATE TRIGGER fail_ack BEFORE UPDATE OF status ON file_state "
            "BEGIN SELECT RAISE(ABORT, 'ack failed'); END"
        )
    with pytest.raises(sqlite3.IntegrityError, match="ack failed"):
        ack(state, second, ("second",))
    state = CollectorState(state.path, source_id=state.source_id)
    with state._connect() as db:
        assert db.execute(
            "SELECT status, compressed_payload FROM file_state ORDER BY observed_at"
        ).fetchall() == [("sent", first.compressed_payload), ("pending", second.compressed_payload)]
        assert db.execute("SELECT event_key FROM event_reference").fetchall() == [("first",)]
        db.execute("DROP TRIGGER fail_ack")
    ack(state, second, ("second",))
    with state._connect() as db:
        assert db.execute("SELECT status, compressed_payload FROM file_state").fetchall() == [
            ("sent", second.compressed_payload)
        ]
        assert db.execute("SELECT event_key FROM event_reference").fetchall() == [("second",)]
