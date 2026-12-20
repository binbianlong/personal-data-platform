"""Run the loader for a source that saves without a database connection or SQL."""

import json
from datetime import UTC, datetime
from threading import Event

from personal_data_platform.loader.deadline import interrupt_after
from personal_data_platform.loader.job import run_loader
from personal_data_platform.sources.owntracks.adapter import OwnTracksSource
from personal_data_platform.sources.owntracks.raw import prepare_location


def test_loader_leaves_persistence_to_the_source():
    key, _, compressed = prepare_location(
        json.dumps({"_type": "location", "tst": 1791504000, "lat": 35, "lon": 139}).encode(),
        device_key="a" * 64,
    )
    raw = OwnTracksSource().parse_raw_key(
        key, storage_created_at=datetime.now(UTC), storage_generation=1
    )

    class Repository:
        def list_raw(self, prefix):
            return [raw] if key.startswith(prefix) else []

        def get_raw(self, key, *, generation):
            assert key == raw.key and generation == 1
            return compressed

    class MemorySource(OwnTracksSource):
        def __init__(self):
            self.locations = {}

        def loaded_ids(self, warehouse, ids=None):
            return self.locations.keys() & set(ids)

        def load(self, warehouse, value, payload, *, reprocess, deadline):
            assert value == raw and not reprocess and deadline > 0
            message = self.decode(value, payload).message
            self.locations[value.logical_key] = (message["lat"], message["lon"])
            return 1

    class IdleWarehouse:
        connection_usable = True
        interrupted = Event()

        def interrupt(self):
            self.interrupted.set()

    source, warehouse = MemorySource(), IdleWarehouse()
    first = run_loader(Repository(), warehouse, source=source)
    repeated = run_loader(Repository(), warehouse, source=source)
    assert (first.succeeded, first.failed, first.records) == (1, 0, 1)
    assert (repeated.succeeded, repeated.skipped) == (0, 1)
    assert source.locations == {raw.logical_key: (35, 139)}
    timer = interrupt_after(warehouse, 0.01)
    timer.join(timeout=1)
    assert warehouse.interrupted.is_set()
