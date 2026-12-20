"""Serialized local collection and ordered Screen Time delivery."""

from __future__ import annotations

import gzip
import json
import sys
import time
import uuid
from collections.abc import Callable
from datetime import UTC, datetime

from personal_data_platform.storage.factory import WarehouseConfig, open_warehouse
from personal_data_platform.storage.warehouse import Warehouse

from .collector import CollectionStats, CollectorSourceError, ScreenTimeCollector
from .collector_state import CollectorState
from .config import CollectorSettings, read_pseudonym_key, read_warehouse_config
from .motherduck import adopted_records, commit_snapshot, has_events
from .source import ScreenTimeSource


def _ensure_initialized(state: CollectorState, warehouse: Warehouse) -> None:
    with state._connect() as connection:
        version = connection.execute("PRAGMA user_version").fetchone()[0]
        if version == 1:
            return
        if version != 0 or has_events(warehouse, source_id=state.source_id):
            raise RuntimeError(
                "Screen Time local reference bootstrap must be verified before collection"
            )
        connection.execute("PRAGMA user_version = 1")


def run_collector(source: ScreenTimeSource, *, watch: bool) -> int:
    """Collect one source with its own settings, state and credentials."""
    pseudonym_key = read_pseudonym_key(source)
    settings = CollectorSettings.from_env(source)
    state = CollectorState(settings.state_db_path, source_id=source.source_id)
    collector = ScreenTimeCollector(
        source=source.segment_source(settings.sync_db_path, settings.segment_directory),
        state=state,
        pseudonym_key=pseudonym_key,
        allowed_device_keys=settings.device_keys,
    )
    return collect(
        collector,
        state,
        source=source,
        warehouse_config=lambda: read_warehouse_config(source),
        poll_seconds=settings.poll_seconds,
        watch=watch,
    )


def collect(
    collector: ScreenTimeCollector,
    state: CollectorState,
    *,
    source: ScreenTimeSource,
    warehouse_config: Callable[[], WarehouseConfig],
    poll_seconds: float,
    watch: bool,
) -> int:
    schema_initialized = False

    def collect_and_load() -> None:
        nonlocal schema_initialized
        run_id = str(uuid.uuid4())
        started = time.monotonic()
        result = "failed"
        stage = "lock"
        details: dict[str, object] = {}

        def capture() -> CollectionStats:
            nonlocal stage
            stage = "collection"
            stats = collector.collect_once(parser_version=source.parser_version)
            details.update(
                devices=stats.devices,
                segments=stats.segments,
                archived=stats.archived,
                skipped=stats.skipped,
                deferred=stats.deferred,
            )
            return stats

        try:
            with state.lock():
                stage = "bootstrap"
                with state._connect() as connection:
                    initialized = connection.execute("PRAGMA user_version").fetchone()[0] == 1
                stats = capture() if initialized else None
                stage = "connection"
                warehouse = open_warehouse(warehouse_config())
                try:
                    stage = "migration"
                    if not schema_initialized:
                        warehouse.migrate()
                        schema_initialized = True
                    if stats is None:
                        stage = "bootstrap"
                        _ensure_initialized(state, warehouse)
                        stats = capture()
                    stage = "delivery"
                    details["loaded"] = _load_pending(state, warehouse, source=source)
                    if stats.deferred:
                        raise CollectorSourceError(
                            f"{stats.deferred} incomplete Screen Time snapshots deferred"
                        )
                    result = "succeeded"
                finally:
                    warehouse.close()
        finally:
            if stage == "lock" and result == "failed":
                result = "deferred"
            print(
                json.dumps(
                    {
                        "event": "screen_time_collection",
                        "run_id": run_id,
                        "source_id": source.source_id,
                        "result": result,
                        "stage": stage,
                        "completed_at": datetime.now(UTC).isoformat(),
                        "duration_seconds": time.monotonic() - started,
                        **details,
                    },
                    sort_keys=True,
                ),
                flush=True,
            )

    if not watch:
        collect_and_load()
        return 0
    try:
        while True:
            try:
                collect_and_load()
            except Exception as error:
                print(
                    f"Screen Time collection failed ({type(error).__name__}): {error}",
                    file=sys.stderr,
                    flush=True,
                )
            time.sleep(poll_seconds)
    except KeyboardInterrupt:
        return 0


def load_pending(state: CollectorState, warehouse: Warehouse, *, source: ScreenTimeSource) -> None:
    """Drain under the same process lock used by collection."""
    with state.lock():
        _load_pending(state, warehouse, source=source)


def _load_pending(state: CollectorState, warehouse: Warehouse, *, source: ScreenTimeSource) -> int:
    if state.source_id != source.source_id:
        raise ValueError("collector state belongs to a different source")
    loaded = 0
    deadline = time.monotonic() + 20 * 60
    _ensure_initialized(state, warehouse)
    state.cleanup_sent_payloads()
    for pending in state.pending(stream=source.stream):
        if time.monotonic() >= deadline:
            raise TimeoutError("Screen Time delivery deadline exceeded")
        identity = pending.identity
        if pending.parser_version is not None and pending.parser_version != source.parser_version:
            raise RuntimeError("pending parser version requires compatible replay")
        raw = source.parse_raw_key(
            identity.object_key, storage_created_at=identity.observed_at, storage_generation=1
        )
        batch = source.decode(raw, gzip.decompress(pending.compressed_payload))
        if batch.parser_version != source.parser_version:
            raise RuntimeError("decoded parser version does not match pinned pending version")
        records = adopted_records(batch)
        keys = [r.event_key for r in records if r.event_key is not None]
        state.pin_parser(identity.object_key, source.parser_version)
        invalidated = state.invalidated_event_keys(raw.key, keys)
        commit_snapshot(
            warehouse, raw, batch, invalidated_event_keys=invalidated, deadline=deadline
        )
        # Exceptions, including an unknown COMMIT outcome, leave this payload pending.
        state.mark_loaded(raw.key, event_keys=keys)
        loaded += 1
    return loaded
