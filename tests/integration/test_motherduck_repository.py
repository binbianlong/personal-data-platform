"""Warehouse source writes have atomic data and only two common ops tables."""

import time
from contextlib import closing
from dataclasses import replace

import pytest

from personal_data_platform.sources.fitbit.lease import acquire_fitbit_lease, release_fitbit_lease
from personal_data_platform.sources.owntracks import motherduck
from personal_data_platform.storage.motherduck import Warehouse, WarehouseConfig, connect
from tests.integration.owntracks.test_owntracks_ingestion import location_store


def test_cloud_connection_is_scoped_to_the_requested_database(monkeypatch):
    import duckdb

    calls = []
    connection = object()

    def open_connection(database, *, config):
        calls.append((database, config))
        return connection

    monkeypatch.setattr(duckdb, "connect", open_connection)
    assert connect(WarehouseConfig("production", "synthetic-token")) is connection
    assert calls == [
        (
            "md:production",
            {"motherduck_token": "synthetic-token", "motherduck_attach_mode": "single"},
        )
    ]


def test_fitbit_lease_preserves_an_owner_from_the_previous_runtime(tmp_path) -> None:
    warehouse = Warehouse(connect(WarehouseConfig(str(tmp_path / "test.duckdb"))))
    try:
        warehouse.migrate()
        warehouse.connection.execute(
            "INSERT INTO ops.job_lock VALUES ('loader', 'first', now() + INTERVAL '1 minute')"
        )
        assert not acquire_fitbit_lease(warehouse, "second", lease_seconds=60)

        release_fitbit_lease(warehouse, "not-the-owner")
        assert not acquire_fitbit_lease(warehouse, "second", lease_seconds=60)

        release_fitbit_lease(warehouse, "first")
        assert acquire_fitbit_lease(warehouse, "second", lease_seconds=60)
    finally:
        warehouse.close()


def test_migration_and_location_load_are_idempotent():
    source, store, _, _ = location_store()
    from personal_data_platform.loader.job import run_loader

    with closing(Warehouse(connect(WarehouseConfig(":memory:")))) as warehouse:
        warehouse.migrate()
        assert run_loader(store, warehouse, source=source).records == 1
        warehouse.migrate()
        assert run_loader(store, warehouse, source=source).skipped == 1
        assert len(motherduck.location_point_ids(warehouse)) == 1
        assert {r for r in warehouse.relation_names() if r.startswith("ops.")} == {
            "ops.job_lock",
            "ops.schema_migration",
        }
        for obsolete in (
            "begin_job",
            "finish_job",
            "finish_collection",
            "mark_failed",
            "succeeded_keys_for",
            "prune_biome_receipts",
            "active_ingestion_states",
            "latest_completed_target_date",
        ):
            assert not hasattr(warehouse, obsolete)


@pytest.mark.parametrize("previously_loaded", [False, True])
def test_source_writer_failure_rolls_back_without_changing_existing_points(
    monkeypatch, previously_loaded
):
    source, store, _, payload = location_store()
    raw = store.list_raw(source.raw_prefixes[0])[0]
    batch = source.decode(raw, payload)
    with closing(Warehouse(connect(WarehouseConfig(":memory:")))) as warehouse:
        warehouse.migrate()
        kwargs = {"reprocess": True, "deadline": time.monotonic() + 10}
        if previously_loaded:
            motherduck.commit_location(warehouse, raw, batch, **kwargs)
        before = warehouse.query_rows("SELECT * FROM base.location_point")
        writer = motherduck.write_batch

        def interrupted(*args, **kwargs):
            writer(*args, **kwargs)
            raise RuntimeError("source failed")

        monkeypatch.setattr(motherduck, "write_batch", interrupted)
        with pytest.raises(RuntimeError, match="source failed"):
            changed = replace(batch, message={**batch.message, "lat": 36})
            motherduck.commit_location(warehouse, raw, changed, **kwargs)
        assert warehouse.query_rows("SELECT * FROM base.location_point") == before
        assert warehouse.connection_usable


def test_location_id_lookup_can_filter_current_event_without_fetching_full_inventory():
    from personal_data_platform.loader.job import run_loader

    source, store, _, _ = location_store()
    raw = store.list_raw(source.raw_prefixes[0])[0]
    with closing(Warehouse(connect(WarehouseConfig(":memory:")))) as warehouse:
        warehouse.migrate()
        run_loader(store, warehouse, source=source)
        assert source.loaded_ids(warehouse, []) == set()
        assert source.loaded_ids(warehouse, [raw.logical_key, "absent"]) == {raw.logical_key}
