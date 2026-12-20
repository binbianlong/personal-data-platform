"""Audit stored Raw against the warehouse and repair objects that never loaded."""

from __future__ import annotations

import uuid
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime

from personal_data_platform.raw.contracts import (
    RawRepository,
    list_source_raw,
    selected_prefixes,
    validate_observations,
)
from personal_data_platform.raw.models import RawObject
from personal_data_platform.sources.contracts import RawSource
from personal_data_platform.storage.warehouse import Warehouse

from .job import run_loader_objects


@dataclass(frozen=True, slots=True)
class ReconciliationResult:
    run_id: str
    status: str
    started_at: datetime
    completed_at: datetime
    raw_object_count: int
    loaded_object_count: int
    missing_object_count: int
    failed_object_count: int
    orphaned_loaded_object_count: int
    details: dict[str, object] = field(default_factory=dict)

    @property
    def ok(self) -> bool:
        return self.status == "succeeded"


def reconcile_raw(
    repository: RawRepository,
    warehouse: Warehouse,
    *,
    source: RawSource,
    prefix: str | None = None,
    repair_missing: bool = True,
    now: datetime | None = None,
    raw_objects: tuple[RawObject, ...] | None = None,
    deadline: float | None = None,
) -> ReconciliationResult:
    """Compare every stored logical ID directly with base, repairing missing objects."""
    if selected_prefixes(source, prefix) != source.raw_prefixes:
        raise ValueError("reconciliation must audit every canonical prefix for the source stream")
    started_at = now or datetime.now(UTC)
    if started_at.tzinfo is None:
        raise ValueError("reconciliation time must be timezone-aware")
    refs = (
        list(validate_observations(source, raw_objects))
        if raw_objects is not None
        else list_source_raw(repository, source, prefix)
    )
    raw_ids = {raw.logical_key for raw in refs}
    loaded_ids = source.loaded_ids(warehouse)
    missing_before = raw_ids - loaded_ids
    repair_summary = None
    if missing_before and repair_missing:
        summary = run_loader_objects(repository, warehouse, refs, source=source, _deadline=deadline)
        repair_summary = asdict(summary)
    loaded_ids = source.loaded_ids(warehouse)
    # A worker may have loaded an upload newer than the initial inventory.
    # Refresh only these candidate orphan IDs, without reconstructing GCS keys.
    if raw_objects is None and loaded_ids - raw_ids:
        raw_ids |= {
            raw.logical_key
            for raw in list_source_raw(repository, source, prefix)
            if raw.logical_key in loaded_ids
        }
    missing, orphaned = raw_ids - loaded_ids, loaded_ids - raw_ids
    failed = int(repair_summary["failed"]) if repair_summary else 0
    ok = not (missing or orphaned or failed)
    details: dict[str, object] = {
        **source.inventory(refs),
        "source_id": source.source_id,
        "stream": source.stream,
        "missing_before_repair": len(missing_before),
        "repair_summary": repair_summary,
        "total_object_count": len(loaded_ids),
        "missing_raw_object_count": len(orphaned),
        "live_loaded_object_count": len(raw_ids & loaded_ids),
        "live_unloaded_object_count": len(missing),
        "orphaned_loaded_object_count": len(orphaned),
    }
    return ReconciliationResult(
        run_id=str(uuid.uuid4()),
        status="succeeded" if ok else "failed",
        started_at=started_at,
        completed_at=datetime.now(UTC),
        raw_object_count=len(raw_ids),
        loaded_object_count=len(raw_ids & loaded_ids),
        missing_object_count=len(missing),
        failed_object_count=failed,
        orphaned_loaded_object_count=len(orphaned),
        details=details,
    )
