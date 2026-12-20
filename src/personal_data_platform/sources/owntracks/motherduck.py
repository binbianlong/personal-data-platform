"""MotherDuck persistence for source-reported OwnTracks locations."""

from __future__ import annotations

from collections.abc import Iterable
from typing import TYPE_CHECKING

from personal_data_platform.raw.models import RawObject
from personal_data_platform.storage.warehouse import Warehouse

from .batch import OwnTracksBatch

if TYPE_CHECKING:
    from duckdb import DuckDBPyConnection


def location_point_ids(warehouse: Warehouse, ids: Iterable[str] | None = None) -> set[str]:
    """Filter incoming IDs; full inventory is reserved for reconciliation."""
    if ids is None:
        rows = warehouse.query_rows("SELECT location_point_id FROM base.location_point")
    else:
        keys = tuple(set(ids))
        if not keys:
            return set()
        rows = warehouse.query_rows(
            "SELECT location_point_id FROM base.location_point "
            "WHERE location_point_id IN (SELECT unnest(?::VARCHAR[]))",
            [keys],
        )
    return {str(row[0]) for row in rows}


def commit_location(
    warehouse: Warehouse,
    raw: RawObject,
    batch: OwnTracksBatch,
    *,
    reprocess: bool,
    deadline: float,
) -> int:
    """Commit one point; a concurrent commit of the same point counts as already loaded."""
    import duckdb

    try:
        with warehouse.transaction(
            "source write", deadline=deadline, defer_commit_conflict=not reprocess
        ) as connection:
            return write_batch(connection, raw, batch, reprocess=reprocess)
    except (duckdb.TransactionException, duckdb.ConstraintException) as error:
        if not reprocess and "duplicate key" in str(error).lower():
            if raw.logical_key in location_point_ids(warehouse, [raw.logical_key]):
                return 0
        raise


def write_batch(
    connection: DuckDBPyConnection, raw: RawObject, batch: OwnTracksBatch, *, reprocess: bool
) -> int:
    # A delayed first delivery must preserve a point already written by a reprocess.
    on_conflict = "DO NOTHING"
    if reprocess:
        on_conflict = """DO UPDATE SET
            device_key=excluded.device_key, observed_at=excluded.observed_at,
            latitude=excluded.latitude, longitude=excluded.longitude,
            accuracy_meters=excluded.accuracy_meters, speed_kmh=excluded.speed_kmh,
            motion_activities=excluded.motion_activities"""
    result = connection.execute(
        f"""INSERT INTO base.location_point (
            location_point_id, device_key, observed_at, latitude, longitude,
            accuracy_meters, speed_kmh, motion_activities
        ) VALUES (?,?,?,?,?,?,?,?)
        ON CONFLICT (location_point_id) {on_conflict}""",
        [
            raw.logical_key,
            raw.subject_key,
            raw.observed_at,
            batch.message["lat"],
            batch.message["lon"],
            batch.message.get("acc"),
            batch.message.get("vel"),
            batch.message.get("motionactivities"),
        ],
    )
    row = result.fetchone()
    assert row is not None
    return int(row[0])
