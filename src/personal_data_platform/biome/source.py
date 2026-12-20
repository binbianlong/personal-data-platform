"""What the iPhone and Mac Screen Time sources have in common."""

from __future__ import annotations

from abc import ABC, abstractmethod
from datetime import datetime
from pathlib import Path

from personal_data_platform.raw.models import RawObject
from personal_data_platform.sources.contracts import Commands, DailyResult, DailyRun

from .collector import BiomeSegmentSource
from .models import ParsedScreenTimeRecord, ScreenTimeBatch
from .parser import DecodedScreenTimeEvent, parse_segb_bytes
from .raw import (
    RAW_SCHEMA_VERSION,
    decode_segment_envelope,
    parse_raw_object_key,
    validate_raw_object_key,
)


class ScreenTimeSource(ABC):
    """A Biome stream collected on this Mac.

    The sources share this code but never their state: settings, Keychain accounts, the pending
    queue, the LaunchAgent and the tables are all named after `source_id`.
    """

    source_id: str
    stream: str
    parser_version: str
    dbt_selector: str
    required_relations: tuple[str, ...]

    label: str
    directory_setting: str
    default_directory: str  # below ~/Library
    device_setting: str
    allows_several_devices: bool

    @property
    def command(self) -> str:
        """The `pdp` command, also used to name Keychain accounts and the LaunchAgent."""
        return self.source_id.replace("_", "-")

    @property
    def env_prefix(self) -> str:
        return f"PDP_{self.source_id.upper()}_"

    @abstractmethod
    def segment_source(self, sync_db_path: Path, directory: Path) -> BiomeSegmentSource:
        """Open the devices and segment files this source may read."""

    @abstractmethod
    def decode_event(self, payload: bytes) -> DecodedScreenTimeEvent: ...

    def add_extra_commands(self, commands: Commands) -> None:
        """Register commands that only this source has."""
        return None

    def add_command(self, commands: Commands) -> None:
        from .cli import configure

        configure(commands.add_parser(self.command, help=f"collect {self.label} Screen Time"), self)

    def run_daily(self, run: DailyRun) -> DailyResult:
        """Leave delivery to the collector, whose own logs show whether it is running."""
        return DailyResult("succeeded", {"collector_liveness": "local_logs"})

    def validate_raw_key(self, key: str) -> None:
        validate_raw_object_key(key, source_id=self.source_id)
        if key.split("/")[4] != self.stream:
            raise ValueError("unsupported source stream")

    def parse_raw_key(
        self, key: str, *, storage_created_at: datetime, storage_generation: int
    ) -> RawObject:
        self.validate_raw_key(key)
        return parse_raw_object_key(
            key,
            source_id=self.source_id,
            storage_created_at=storage_created_at,
            storage_generation=storage_generation,
        )

    def parse_segment(
        self, raw: RawObject, segment: bytes, *, segment_kind: str = "events"
    ) -> list[ParsedScreenTimeRecord]:
        return parse_segb_bytes(
            raw,
            segment,
            segment_kind=segment_kind,
            decode_event=self.decode_event,
            parser_version=self.parser_version,
        )

    def decode(self, raw: RawObject, payload: bytes) -> ScreenTimeBatch:
        if (raw.source_id, raw.stream, raw.schema_version) != (
            self.source_id,
            self.stream,
            RAW_SCHEMA_VERSION,
        ):
            raise ValueError("Raw source, stream or schema version does not match Screen Time")
        self.validate_raw_key(raw.key)
        segment, kind = decode_segment_envelope(payload)
        records = [] if kind == "tombstones" else self.parse_segment(raw, segment)
        return ScreenTimeBatch(records, parser_version=self.parser_version, segment_kind=kind)
