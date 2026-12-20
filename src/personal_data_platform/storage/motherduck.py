"""MotherDuck/DuckDB connection and transaction boundary shared by every source."""

from __future__ import annotations

import os
import re
import time
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any, cast
from uuid import uuid4

from personal_data_platform.network_diagnostics import instrument_connection, network_phase
from personal_data_platform.storage.migrations import apply_migrations
from personal_data_platform.storage.warehouse import WarehouseConnectionError

if TYPE_CHECKING:
    from duckdb import DuckDBPyConnection


@dataclass(frozen=True, slots=True)
class WarehouseConfig:
    """Connection details with secrets kept outside serialized settings."""

    database: str
    token: str | None = None

    @classmethod
    def from_env(cls) -> WarehouseConfig:
        database = os.environ.get("MOTHERDUCK_DATABASE")
        if not database:
            raise ValueError("MOTHERDUCK_DATABASE is required")
        return cls(database=database, token=os.environ.get("MOTHERDUCK_TOKEN"))

    def dbt_environment(self, *, target: str) -> dict[str, str]:
        if target == "prod":
            if not self.token:
                raise ValueError("MOTHERDUCK_TOKEN is required for the production dbt target")
            return {
                "MOTHERDUCK_DATABASE": self.database,
                "DBT_ENV_SECRET_MOTHERDUCK_TOKEN": self.token,
            }
        if target == "local":
            return {"DBT_DUCKDB_PATH": self.database}
        return {}


def connect(config: WarehouseConfig) -> DuckDBPyConnection:
    """Connect to MotherDuck, or to a local DuckDB file for tests."""

    try:
        import duckdb
    except ImportError as error:  # pragma: no cover - packaging failure
        raise RuntimeError("duckdb is required for warehouse access") from error

    if config.token is None and (
        config.database == ":memory:" or config.database.endswith((".duckdb", ".db"))
    ):
        with network_phase("db_connect"):
            return duckdb.connect(config.database)
    if not config.token:
        raise ValueError("MOTHERDUCK_TOKEN is required for a MotherDuck database")
    with network_phase("db_connect"):
        return duckdb.connect(
            f"md:{config.database}",
            config={"motherduck_token": config.token, "motherduck_attach_mode": "single"},
        )


def _require_time(deadline: float | None) -> None:
    if deadline is not None and time.monotonic() >= deadline:
        raise TimeoutError("warehouse write deadline exceeded")


class Warehouse:
    """Run each source's own statements atomically, with no remote ingestion receipts."""

    def __init__(self, connection: DuckDBPyConnection) -> None:
        self.connection = cast("DuckDBPyConnection", instrument_connection(connection))
        self.connection_usable = True

    def close(self) -> None:
        self.connection.close()

    def migrate(self, migrations: Path | None = None, *, allow_upgrade: bool = False) -> None:
        apply_migrations(self, migrations, allow_upgrade=allow_upgrade)

    @contextmanager
    def transaction(
        self,
        operation: str,
        *,
        deadline: float | None = None,
        defer_commit_conflict: bool = False,
    ) -> Iterator[DuckDBPyConnection]:
        """Commit everything written on the yielded connection, or nothing.

        A write that outlives its `time.monotonic()` deadline rolls back. After an unknown
        outcome the connection stays unusable, except that `defer_commit_conflict` re-raises
        a commit the database is known to have rejected for a duplicate key.
        """
        _require_time(deadline)
        if not self.connection_usable:
            raise WarehouseConnectionError("reopen warehouse after an uncertain transaction")
        try:
            self.connection.execute("BEGIN TRANSACTION")
        except Exception as error:
            self.connection_usable = False
            raise WarehouseConnectionError(f"cannot begin {operation}; reopen warehouse") from error
        try:
            yield self.connection
            _require_time(deadline)
        except BaseException:
            try:
                self.connection.execute("ROLLBACK")
            except Exception as error:
                self.connection_usable = False
                raise WarehouseConnectionError(f"{operation} rollback failed") from error
            raise
        try:
            self.connection.execute("COMMIT")
        except Exception as error:
            if defer_commit_conflict:
                import duckdb

                if isinstance(
                    error, (duckdb.TransactionException, duckdb.ConstraintException)
                ) and (
                    "PRIMARY KEY or UNIQUE constraint violation" in str(error)
                    and "duplicate key" in str(error)
                ):
                    # A rejected INSERT is known not to have committed.
                    # Confirm that its transaction ended before reusing this connection.
                    try:
                        self.connection.execute("BEGIN TRANSACTION")
                        self.connection.execute("ROLLBACK")
                    except Exception as cleanup_error:
                        self.connection_usable = False
                        raise WarehouseConnectionError(
                            f"{operation} abort could not be verified"
                        ) from cleanup_error
                    raise
            self.connection_usable = False
            raise WarehouseConnectionError(f"{operation} commit outcome unknown") from error

    def interrupt(self) -> None:
        if self.connection_usable:
            self.connection.interrupt()

    def query_value(self, sql: str, parameters: list[Any] | None = None) -> Any:
        row = self.connection.execute(sql, parameters or []).fetchone()
        return None if row is None else row[0]

    def query_rows(self, sql: str, parameters: list[Any] | None = None) -> list[tuple[Any, ...]]:
        return self.connection.execute(sql, parameters or []).fetchall()

    def relation_names(self) -> set[str]:
        rows = self.connection.execute(
            "SELECT table_schema || '.' || table_name FROM information_schema.tables "
            "WHERE table_catalog = current_database() AND table_schema IN ('base', 'marts', 'ops')"
        ).fetchall()
        return {row[0] for row in rows}

    def check_relation(self, relation: str) -> None:
        if re.fullmatch(r"(?:base|marts|ops)\.[a-z_][a-z0-9_]*", relation) is None:
            raise ValueError(f"invalid warehouse relation: {relation}")
        self.connection.execute(f"SELECT count(*) FROM {relation}").fetchone()

    def require_empty_target(self) -> None:
        count = self.connection.execute(
            "SELECT count(*) FROM information_schema.tables "
            "WHERE table_catalog = current_database() "
            "AND table_schema NOT IN ('information_schema', 'pg_catalog')"
        ).fetchone()
        if count is not None and count[0]:
            raise ValueError("rebuild target must not contain existing tables or views")

    def probe(self) -> dict[str, object]:
        """Exercise DDL and DML in the caller's isolated test database."""
        table = f"probe_{uuid4().hex}"
        self.connection.execute("CREATE SCHEMA IF NOT EXISTS preflight")
        try:
            self.connection.execute(f"CREATE TABLE preflight.{table} (value INTEGER NOT NULL)")
            self.connection.execute(f"INSERT INTO preflight.{table} VALUES (42)")
            row = self.connection.execute(f"SELECT value FROM preflight.{table}").fetchone()
            if row is None or row[0] != 42:
                raise RuntimeError("MotherDuck preflight round trip returned the wrong value")
            return {"ok": True, "tested_at": datetime.now(UTC).isoformat()}
        finally:
            self.connection.execute(f"DROP TABLE IF EXISTS preflight.{table}")
