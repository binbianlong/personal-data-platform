"""Let only one Fitbit run acquire and write at a time, using one expiring warehouse row."""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING

from personal_data_platform.storage.warehouse import Warehouse, WarehouseConnectionError

if TYPE_CHECKING:
    from duckdb import DuckDBPyConnection

# Keep the persisted key so old and new Fitbit clients exclude one another during rollout.
_LEASE_KEY = "loader"


class FitbitLeaseBusy(RuntimeError):
    """Another Fitbit run is acquiring data."""


class FitbitLeaseLost(RuntimeError):
    """The Fitbit acquisition lease no longer permits a write."""


def acquire_fitbit_lease(warehouse: Warehouse, owner_id: str, *, lease_seconds: int) -> bool:
    import duckdb

    now = datetime.now(UTC)
    expires_at = now + timedelta(seconds=lease_seconds)
    try:
        with warehouse.transaction("lease acquisition", defer_commit_conflict=True) as connection:
            current = connection.execute(
                "SELECT owner_id, expires_at FROM ops.job_lock WHERE job_name=?", [_LEASE_KEY]
            ).fetchone()
            if current is not None and current[0] != owner_id and current[1] > now:
                return False
            if current is None:
                connection.execute(
                    "INSERT INTO ops.job_lock VALUES (?, ?, ?)", [_LEASE_KEY, owner_id, expires_at]
                )
            else:
                connection.execute(
                    "UPDATE ops.job_lock SET owner_id=?, expires_at=? WHERE job_name=?",
                    [owner_id, expires_at, _LEASE_KEY],
                )
    except (duckdb.TransactionException, duckdb.ConstraintException):
        return False
    return True


def require_fitbit_lease(
    warehouse: Warehouse, owner_id: str, *, remaining_seconds: int = 1
) -> None:
    """Check ownership before a Fitbit API request or snapshot transaction."""
    if not warehouse.connection_usable:
        raise WarehouseConnectionError("reopen warehouse after an uncertain transaction")
    rows = warehouse.query_rows(
        "SELECT owner_id, expires_at FROM ops.job_lock WHERE job_name=?", [_LEASE_KEY]
    )
    threshold = datetime.now(UTC) + timedelta(seconds=remaining_seconds)
    if not rows or rows[0][0] != owner_id or rows[0][1] <= threshold:
        raise FitbitLeaseLost("Fitbit lease ownership lost or insufficient time remains")


def fence_fitbit_lease(
    connection: DuckDBPyConnection, owner_id: str, *, remaining_seconds: int = 1
) -> None:
    """Write the shared row inside a transaction to conflict with takeover."""
    threshold = datetime.now(UTC) + timedelta(seconds=remaining_seconds)
    # A real expiry-column write establishes the dependency on takeover.
    # DuckDB's RETURNING path and no-op updates do not reliably do this.
    # The one-microsecond reduction never extends the lease.
    row = connection.execute(
        "UPDATE ops.job_lock SET expires_at=expires_at - INTERVAL 1 MICROSECOND "
        "WHERE job_name=? AND owner_id=? AND expires_at>?",
        [_LEASE_KEY, owner_id, threshold + timedelta(microseconds=1)],
    ).fetchone()
    if row is None or row[0] != 1:
        raise FitbitLeaseLost("Fitbit lease ownership lost or insufficient time remains")


def release_fitbit_lease(warehouse: Warehouse, owner_id: str) -> None:
    if not warehouse.connection_usable:
        return
    with warehouse.transaction("lease release") as connection:
        connection.execute(
            "DELETE FROM ops.job_lock WHERE job_name=? AND owner_id=?", [_LEASE_KEY, owner_id]
        )


@contextmanager
def fitbit_sync_lease(warehouse: Warehouse, owner: str) -> Iterator[None]:
    """Hold the acquisition lease for daily repair or manual range sync."""
    if not acquire_fitbit_lease(warehouse, owner, lease_seconds=125 * 60):
        raise FitbitLeaseBusy("another Fitbit sync holds the lease")
    try:
        yield
    finally:
        if warehouse.connection_usable:
            release_fitbit_lease(warehouse, owner)
