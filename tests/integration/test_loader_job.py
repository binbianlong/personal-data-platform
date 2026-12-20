"""Generation-pinned loading retries invalid Raw and preserves committed points."""

import time
from contextlib import closing
from dataclasses import replace
from types import SimpleNamespace

import pytest

from personal_data_platform.loader.job import run_loader, run_loader_objects
from personal_data_platform.sources.fitbit.lease import acquire_fitbit_lease
from personal_data_platform.sources.owntracks.motherduck import location_point_ids
from personal_data_platform.sources.registry import get_source
from personal_data_platform.storage.motherduck import Warehouse, WarehouseConfig, connect
from tests.integration.owntracks.test_location_point import Store


@pytest.mark.parametrize(
    "field,value",
    [
        ("source_id", "other"),
        ("stream", "other"),
        ("schema_version", 3),
        ("subject_key", "b" * 64),
        ("logical_key", "wrong"),
    ],
)
def test_loader_rejects_inconsistent_metadata_before_reading(field, value):
    store = Store()
    raw = store.add()
    with closing(Warehouse(connect(WarehouseConfig(":memory:")))) as warehouse:
        warehouse.migrate()
        with pytest.raises(ValueError):
            run_loader_objects(
                store, warehouse, [replace(raw, **{field: value})], source=get_source("owntracks")
            )
        assert not store.reads
        assert not location_point_ids(warehouse)


def test_loader_continues_after_poison_object_and_retries_it():
    store = Store()
    first, second = store.add(), store.add(lat=36)
    original = store.objects[first.key]
    store.objects[first.key] = first, b"corrupt"
    with closing(Warehouse(connect(WarehouseConfig(":memory:")))) as warehouse:
        warehouse.migrate()
        outcome = run_loader(store, warehouse, source=get_source("owntracks"))
        assert (outcome.failed, outcome.succeeded, outcome.records) == (1, 1, 1)
        store.objects[first.key] = original
        outcome = run_loader(store, warehouse, source=get_source("owntracks"))
        assert (outcome.failed, outcome.succeeded, outcome.skipped) == (0, 1, 1)
        assert location_point_ids(warehouse) == {first.logical_key, second.logical_key}


def test_scheduled_loader_writes_while_fitbit_holds_the_lease():
    store = Store()
    store.add()
    with closing(Warehouse(connect(WarehouseConfig(":memory:")))) as warehouse:
        warehouse.migrate()
        acquire_fitbit_lease(warehouse, "other", lease_seconds=7500)
        summary = run_loader(store, warehouse, source=get_source("owntracks"))
        assert summary.succeeded == len(store.reads) == 1
        assert warehouse.query_value("SELECT owner_id FROM ops.job_lock") == "other"


def test_warehouse_deadline_interrupts_a_blocking_query():

    import duckdb

    from personal_data_platform.loader.deadline import interrupt_after
    from personal_data_platform.storage.motherduck import Warehouse, WarehouseConfig, connect

    warehouse = Warehouse(connect(WarehouseConfig(":memory:")))
    started = time.monotonic()
    timer = interrupt_after(warehouse, 0.05)
    try:
        with pytest.raises(duckdb.InterruptException):
            warehouse.query_value("SELECT sum(i) FROM range(1000000000000) t(i)")
        assert time.monotonic() - started < 5
    finally:
        timer.cancel()
        warehouse.close()


def test_loader_deadline_interrupts_database_work(monkeypatch):

    from personal_data_platform.loader.deadline import interrupt_after
    from personal_data_platform.loader.job import run_loader_objects
    from personal_data_platform.sources.registry import get_source

    warehouse = Warehouse(connect(WarehouseConfig(":memory:")))
    warehouse.migrate()
    source = get_source("owntracks")
    monkeypatch.setattr(
        source,
        "loaded_ids",
        lambda warehouse, ids: warehouse.query_value(
            "SELECT sum(i) FROM range(1000000000000) t(i)"
        ),
    )
    started = time.monotonic()
    fallback = interrupt_after(warehouse, 3)
    try:
        with pytest.raises(Exception):
            run_loader_objects(
                SimpleNamespace(),
                warehouse,
                (),
                source=source,
                _deadline=started + 1.2,
            )
        assert time.monotonic() - started < 2
        assert warehouse.query_value("SELECT count(*) FROM ops.job_lock") == 0
    finally:
        fallback.cancel()
        warehouse.close()
