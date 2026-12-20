"""Warehouse operations shared by every source; each source owns the SQL it runs here."""

from __future__ import annotations

from contextlib import AbstractContextManager
from typing import TYPE_CHECKING, Any, Protocol

if TYPE_CHECKING:
    from duckdb import DuckDBPyConnection


class WarehouseConnectionError(RuntimeError):
    """Reopen the warehouse before deciding whether a write committed."""


class Warehouse(Protocol):
    @property
    def connection_usable(self) -> bool: ...

    def close(self) -> None: ...
    def migrate(self, *, allow_upgrade: bool = False) -> None: ...
    def interrupt(self) -> None: ...

    def transaction(
        self,
        operation: str,
        *,
        deadline: float | None = None,
        defer_commit_conflict: bool = False,
    ) -> AbstractContextManager[DuckDBPyConnection]: ...

    def query_value(self, sql: str, parameters: list[Any] | None = None) -> Any: ...
    def query_rows(
        self, sql: str, parameters: list[Any] | None = None
    ) -> list[tuple[Any, ...]]: ...
    def relation_names(self) -> set[str]: ...
    def check_relation(self, relation: str) -> None: ...
    def require_empty_target(self) -> None: ...
    def probe(self) -> dict[str, object]: ...
