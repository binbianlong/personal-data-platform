"""What the platform asks of every source, and what a source that keeps Raw adds."""

from __future__ import annotations

import argparse
import time
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, field
from datetime import datetime
from typing import Literal, Protocol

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


class RawRepository(Protocol):
    def list_raw(self, prefix: str) -> Iterable[RawObject]: ...

    def get_raw(self, key: str, *, generation: int) -> bytes: ...


class RawCodec(Protocol):
    source_id: str
    stream: str
    schema_versions: tuple[int, ...]
    raw_prefixes: tuple[str, ...]
    raw_suffixes: tuple[str, ...]

    def validate_raw_key(self, key: str) -> None: ...

    def parse_raw_key(
        self, key: str, *, storage_created_at: datetime, storage_generation: int
    ) -> RawObject: ...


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


def selected_prefixes(source: RawCodec, prefix: str | None = None) -> tuple[str, ...]:
    """Resolve a complete source inventory or an explicitly narrowed prefix."""
    prefixes = source.raw_prefixes
    if not prefixes or any(not value.endswith("/") for value in prefixes):
        raise ValueError("source Raw prefixes must be non-empty directories")
    if any(
        left.startswith(right)
        for index, left in enumerate(prefixes)
        for other, right in enumerate(prefixes)
        if index != other
    ):
        raise ValueError("source Raw prefixes must not overlap")
    if prefix is None:
        return prefixes
    if not prefix.endswith("/") or not any(prefix.startswith(value) for value in prefixes):
        raise ValueError("Raw prefix must be a directory inside the selected source namespace")
    return (prefix,)


def validate_observations(source: RawCodec, observations: Iterable[RawObject]) -> list[RawObject]:
    """Reject mixed scopes and metadata that disagrees with its immutable key."""
    materialized = list(observations)
    if len({value.key for value in materialized}) != len(materialized):
        raise RuntimeError("raw object listing returned duplicate keys")
    for raw in materialized:
        if (
            raw.source_id != source.source_id
            or raw.stream != source.stream
            or raw.schema_version not in source.schema_versions
        ):
            raise ValueError(f"Raw object does not belong to the selected source/stream: {raw.key}")
        source.validate_raw_key(raw.key)
        parsed = source.parse_raw_key(
            raw.key,
            storage_created_at=raw.storage_created_at,
            storage_generation=raw.storage_generation,
        )
        if parsed != raw:
            raise ValueError(f"Raw object metadata does not match its key: {raw.key}")
    return sorted(materialized, key=lambda value: (value.observed_at, value.key))


def list_source_raw(
    repository: RawRepository, source: RawCodec, prefix: str | None = None
) -> list[RawObject]:
    observations: list[RawObject] = []
    for selected in selected_prefixes(source, prefix):
        values = list(repository.list_raw(selected))
        if any(not value.key.startswith(selected) for value in values):
            raise ValueError("Raw listing returned an object outside the requested prefix")
        observations.extend(values)
    return validate_observations(source, observations)
