"""OwnTracks location source contract, including reloading its stored Raw."""

from __future__ import annotations

from collections.abc import Iterable, Sequence
from datetime import UTC, datetime

from personal_data_platform.raw.contracts import RawRepository
from personal_data_platform.raw.models import RawObject
from personal_data_platform.sources.contracts import Commands, DailyResult, DailyRun
from personal_data_platform.storage.warehouse import Warehouse

from .batch import OwnTracksBatch
from .motherduck import commit_location, location_point_ids
from .raw import RAW_PREFIX, location_message, parse_raw_key


class OwnTracksSource:
    source_id = "owntracks"
    stream = "location"
    schema_versions: tuple[int, ...] = (1,)
    parser_version = "owntracks-location-v2"
    raw_prefixes: tuple[str, ...] = (RAW_PREFIX,)
    raw_suffixes: tuple[str, ...] = (".json.gz",)
    required_relations: tuple[str, ...] = ("base.location_point",)
    dbt_selector = "tag:owntracks"

    def add_command(self, commands: Commands) -> None:
        from .cli import configure

        configure(commands.add_parser("owntracks", help="receive OwnTracks locations"))

    def run_daily(self, run: DailyRun) -> DailyResult:
        """Load stored Raw that never reached the warehouse and compare both inventories."""
        from personal_data_platform.loader.reconciliation import reconcile_raw

        result = reconcile_raw(
            self.repository_from_env(), run.warehouse, source=self, deadline=run.deadline
        )
        return DailyResult("succeeded" if result.ok else "failed", result.details)

    def validate_raw_key(self, key: str) -> None:
        parse_raw_key(key, storage_created_at=datetime.now(UTC), storage_generation=1)

    def parse_raw_key(
        self, key: str, *, storage_created_at: datetime, storage_generation: int
    ) -> RawObject:
        return parse_raw_key(
            key, storage_created_at=storage_created_at, storage_generation=storage_generation
        )

    def decode(self, raw: RawObject, payload: bytes) -> OwnTracksBatch:
        if (raw.source_id, raw.stream, raw.schema_version) != (self.source_id, self.stream, 1):
            raise ValueError("Raw does not belong to OwnTracks location")
        self.validate_raw_key(raw.key)
        message = location_message(payload, from_raw=True)
        if message is None:
            raise ValueError("OwnTracks Raw must contain a location")
        timestamp = message["tst"]
        assert isinstance(timestamp, int)
        if datetime.fromtimestamp(timestamp, UTC) != raw.observed_at:
            raise ValueError("OwnTracks Raw timestamp does not match payload")
        return OwnTracksBatch(message, parser_version=self.parser_version)

    def repository_from_env(self) -> RawRepository:
        from personal_data_platform.storage.gcs import GCSRawRepository

        return GCSRawRepository.from_env(source=self)

    def loaded_ids(self, warehouse: Warehouse, ids: Iterable[str] | None = None) -> set[str]:
        return location_point_ids(warehouse, ids)

    def load(
        self,
        warehouse: Warehouse,
        raw: RawObject,
        payload: bytes,
        *,
        reprocess: bool,
        deadline: float,
    ) -> int:
        batch = self.decode(raw, payload)
        return commit_location(warehouse, raw, batch, reprocess=reprocess, deadline=deadline)

    def inventory(self, observations: Sequence[RawObject]) -> dict[str, object]:
        return {
            "device_count": len({raw.subject_key for raw in observations}),
            "location_object_count": len(observations),
        }
