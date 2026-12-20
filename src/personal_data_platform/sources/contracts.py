"""What the platform asks of every source, and what a source that keeps Raw adds."""

from __future__ import annotations

import argparse
import time
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, field
from datetime import datetime
from typing import Literal, Protocol

from personal_data_platform.raw.contracts import RawCodec, RawRepository
from personal_data_platform.raw.models import RawObject
from personal_data_platform.storage.warehouse import Warehouse, WarehouseConnectionError

type Commands = argparse._SubParsersAction[argparse.ArgumentParser]


@dataclass(frozen=True, slots=True)
class DailyRun:
    """One daily execution, lent to each source in turn."""

    run_id: str
    now: datetime
    warehouse: Warehouse
    deadline: float  # time.monotonic()

    def remaining_seconds(self) -> int:
        seconds = int(self.deadline - time.monotonic())
        if seconds <= 0:
            raise TimeoutError("daily reconciliation deadline exceeded")
        if not self.warehouse.connection_usable:
            raise WarehouseConnectionError("daily warehouse connection is unusable")
        return seconds


@dataclass(frozen=True, slots=True)
class DailyResult:
    """A deferred source is being handled by another run: neither a failure nor a success."""

    status: Literal["succeeded", "failed", "deferred"]
    details: dict[str, object] = field(default_factory=dict)


class Source(Protocol):
    """Implement this and add the class to the registry to connect a new source.

    Saving stays inside the source: open `warehouse.transaction(...)` and run its own SQL.
    """

    source_id: str
    stream: str
    dbt_selector: str
    # The daily job reports a failure when one of these is missing or cannot be queried.
    required_relations: tuple[str, ...]

    def add_command(self, commands: Commands) -> None:
        """Register `pdp <command>` and set its handler as the `run` default."""

    def run_daily(self, run: DailyRun) -> DailyResult:
        """Repair recent data; raise only when the remaining sources must not continue."""


class RawSource(Source, RawCodec, Protocol):
    """A source whose stored Raw can be loaded again by the loader and rebuild."""

    def repository_from_env(self) -> RawRepository: ...

    def loaded_ids(self, warehouse: Warehouse, ids: Iterable[str] | None = None) -> set[str]:
        """Return the saved logical keys, limited to `ids` unless it is None."""

    def load(
        self,
        warehouse: Warehouse,
        raw: RawObject,
        payload: bytes,
        *,
        reprocess: bool,
        deadline: float,
    ) -> int:
        """Decode and commit one object, returning the number of changed records."""

    def inventory(self, observations: Sequence[RawObject]) -> dict[str, object]: ...
