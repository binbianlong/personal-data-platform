"""Fitbit transactions reject stale owners; Screen Time commits independently."""

import time
from datetime import UTC, datetime, timedelta

import duckdb
import pytest

from personal_data_platform.biome.models import ScreenTimeBatch
from personal_data_platform.biome.motherduck import commit_snapshot, has_events
from personal_data_platform.sources.fitbit import lease
from personal_data_platform.sources.fitbit.lease import (
    FitbitLeaseLost,
    acquire_fitbit_lease,
    fence_fitbit_lease,
    release_fitbit_lease,
    require_fitbit_lease,
)
from personal_data_platform.storage.motherduck import Warehouse, WarehouseConfig, connect
from personal_data_platform.storage.warehouse import WarehouseConnectionError
from tests.screen_time_helpers import _raw, _record


@pytest.fixture
def warehouse():
    value = Warehouse(connect(WarehouseConfig(":memory:")))
    value.migrate()
    yield value
    value.close()


def test_screen_commit_is_independent_of_fitbit_lease_and_has_events_whitelist(warehouse):
    raw = _raw()
    batch = ScreenTimeBatch([_record(raw)], parser_version="app-in-focus-v1")
    assert not has_events(warehouse, source_id=raw.source_id)
    with pytest.raises(ValueError):
        has_events(warehouse, source_id="location_point")
    assert acquire_fitbit_lease(warehouse, "owner", lease_seconds=120)
    assert (
        commit_snapshot(
            warehouse, raw, batch, invalidated_event_keys=(), deadline=time.monotonic() + 10
        )
        == 1
    )
    assert has_events(warehouse, source_id=raw.source_id)
    require_fitbit_lease(warehouse, "owner")
    assert warehouse.relation_names() & {"ops.job_lock", "ops.schema_migration"} == {
        "ops.job_lock",
        "ops.schema_migration",
    }
    assert not hasattr(warehouse, "mark_failed")


def test_release_does_not_delete_other_owner(warehouse):
    assert acquire_fitbit_lease(warehouse, "new", lease_seconds=120)
    release_fitbit_lease(warehouse, "old")
    require_fitbit_lease(warehouse, "new")


@pytest.mark.parametrize("takeover_first", [False, True])
def test_independent_connections_fence_takeover(tmp_path, takeover_first):
    path = str(tmp_path / "fence.duckdb")
    first = Warehouse(connect(WarehouseConfig(path)))
    first.migrate()
    second = Warehouse(connect(WarehouseConfig(path)))
    try:
        assert acquire_fitbit_lease(first, "old", lease_seconds=120)
        first.connection.execute("BEGIN")
        require_fitbit_lease(first, "old")
        if takeover_first:
            second.connection.execute(
                "UPDATE ops.job_lock SET expires_at=?", [datetime.now(UTC) - timedelta(seconds=1)]
            )
            assert acquire_fitbit_lease(second, "new", lease_seconds=120)
            with pytest.raises((duckdb.TransactionException, FitbitLeaseLost)):
                fence_fitbit_lease(first.connection, "old")
        else:
            fence_fitbit_lease(first.connection, "old")
            with pytest.raises(duckdb.TransactionException):
                second.connection.execute(
                    "UPDATE ops.job_lock SET owner_id='new', expires_at=expires_at + INTERVAL 1 SECOND"
                )
        first.connection.execute("ROLLBACK")
        if takeover_first:
            with pytest.raises(FitbitLeaseLost):
                require_fitbit_lease(first, "old")
            release_fitbit_lease(first, "old")
            require_fitbit_lease(second, "new")
    finally:
        first.close()
        second.close()


@pytest.mark.parametrize("phase", ["BEGIN TRANSACTION", "COMMIT", "ROLLBACK"])
def test_uncertain_screen_transaction_stops_connection(warehouse, monkeypatch, phase):
    connection = warehouse.connection

    class Uncertain:
        def execute(self, sql, *args):
            if sql == phase:
                raise OSError("connection lost")
            return connection.execute(sql, *args)

    warehouse.connection = Uncertain()
    if phase == "ROLLBACK":
        monkeypatch.setattr(
            "personal_data_platform.biome.motherduck.write_state",
            lambda *a, **kw: (_ for _ in ()).throw(ValueError("bad write")),
        )
    try:
        with pytest.raises(WarehouseConnectionError):
            commit_snapshot(
                warehouse,
                _raw(),
                ScreenTimeBatch([_record(_raw())], parser_version="app-in-focus-v1"),
                invalidated_event_keys=(),
                deadline=time.monotonic() + 10,
            )
        assert not warehouse.connection_usable
    finally:
        warehouse.connection = connection
        try:
            connection.execute("ROLLBACK")
        except duckdb.TransactionException:
            pass


@pytest.mark.parametrize("race", ["after_select", "before_commit"])
def test_competing_acquisition_defers_without_poisoning_connection(tmp_path, race):
    path = str(tmp_path / "acquire.duckdb")
    first = Warehouse(connect(WarehouseConfig(path)))
    first.migrate()
    second = Warehouse(connect(WarehouseConfig(path)))
    original = first.connection

    class CompetingAcquisition:
        def execute(self, sql, *args):
            if race == "before_commit" and sql == "COMMIT":
                assert acquire_fitbit_lease(second, "second", lease_seconds=120)
            result = original.execute(sql, *args)
            if race == "after_select" and sql.startswith("SELECT owner_id, expires_at"):
                assert acquire_fitbit_lease(second, "second", lease_seconds=120)
            return result

        def __getattr__(self, name):
            return getattr(original, name)

    first.connection = CompetingAcquisition()
    try:
        assert not acquire_fitbit_lease(first, "first", lease_seconds=120)
        assert first.connection_usable
        require_fitbit_lease(second, "second")
        # The losing transaction was aborted, and a new transaction is usable.
        first.connection = original
        release_fitbit_lease(second, "second")
        assert acquire_fitbit_lease(first, "retry", lease_seconds=120)
    finally:
        first.close()
        second.close()


@pytest.mark.parametrize("margin,allowed", [(1, False), (2, True)])
def test_fence_shortening_preserves_required_remaining_time(
    warehouse, monkeypatch, margin, allowed
):
    now = datetime.now(UTC)

    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return now

    assert acquire_fitbit_lease(warehouse, "owner", lease_seconds=120)
    expires = now + timedelta(seconds=1, microseconds=margin)
    warehouse.connection.execute("UPDATE ops.job_lock SET expires_at=?", [expires])
    monkeypatch.setattr(lease, "datetime", Clock)
    if allowed:
        with warehouse.transaction("fencing margin") as connection:
            fence_fitbit_lease(connection, "owner", remaining_seconds=1)
        result = warehouse.query_value("SELECT expires_at FROM ops.job_lock")
        assert result == expires - timedelta(microseconds=1)
        assert result > now + timedelta(seconds=1)
    else:
        with pytest.raises(FitbitLeaseLost):
            with warehouse.transaction("fencing margin") as connection:
                fence_fitbit_lease(connection, "owner", remaining_seconds=1)
        assert warehouse.query_value("SELECT expires_at FROM ops.job_lock") == expires


@pytest.mark.parametrize("committed", [False, True])
@pytest.mark.parametrize("error_type", [OSError, duckdb.TransactionException])
def test_unknown_lease_acquisition_commit_keeps_connection_unusable(
    warehouse, committed, error_type
):
    original = warehouse.connection
    statements_after_loss = []

    class LostResponse:
        lost = False

        def execute(self, sql, *args):
            if self.lost:
                statements_after_loss.append(sql)
            if sql == "COMMIT":
                if committed:
                    original.execute(sql, *args)
                self.lost = True
                raise error_type("lease commit response lost")
            return original.execute(sql, *args)

        def __getattr__(self, name):
            return getattr(original, name)

    warehouse.connection = LostResponse()
    try:
        with pytest.raises(WarehouseConnectionError, match="commit outcome unknown"):
            acquire_fitbit_lease(warehouse, "owner", lease_seconds=120)
        assert not warehouse.connection_usable
        release_fitbit_lease(warehouse, "owner")
        assert statements_after_loss == []
    finally:
        warehouse.connection = original
