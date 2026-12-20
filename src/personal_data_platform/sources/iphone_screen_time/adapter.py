"""Screen Time source contract; the collector on the Mac saves its own events."""

from __future__ import annotations

from datetime import datetime

from personal_data_platform.raw.models import RawObject
from personal_data_platform.sources.contracts import Commands, DailyResult, DailyRun

from .batch import IPhoneScreenTimeBatch
from .parser import PARSER_VERSION, parse_segb_bytes
from .raw import (
    APP_IN_FOCUS_STREAM,
    RAW_SCHEMA_VERSION,
    decode_segment_envelope,
    parse_raw_object_key,
    validate_raw_object_key,
)


class IPhoneScreenTimeSource:
    """Read stored Screen Time observations into events."""

    source_id = "iphone_screen_time"
    stream = APP_IN_FOCUS_STREAM
    schema_versions: tuple[int, ...] = (RAW_SCHEMA_VERSION,)
    parser_version = PARSER_VERSION
    required_relations: tuple[str, ...] = (
        "base.iphone_screen_time_event",
        "marts.iphone_screen_time_interval",
        "marts.daily_iphone_screen_time_total",
    )
    dbt_selector = "tag:iphone_screen_time"

    def add_command(self, commands: Commands) -> None:
        from .cli import configure

        configure(commands.add_parser("iphone-screen-time", help="collect iPhone Screen Time"))

    def run_daily(self, run: DailyRun) -> DailyResult:
        """Leave delivery to the collector, whose own logs show whether it is running."""
        return DailyResult("succeeded", {"collector_liveness": "local_logs"})

    def validate_raw_key(self, key: str) -> None:
        validate_raw_object_key(key)

    def parse_raw_key(
        self, key: str, *, storage_created_at: datetime, storage_generation: int
    ) -> RawObject:
        self.validate_raw_key(key)
        return parse_raw_object_key(
            key,
            storage_created_at=storage_created_at,
            storage_generation=storage_generation,
        )

    def decode(self, raw: RawObject, payload: bytes) -> IPhoneScreenTimeBatch:
        if (
            raw.source_id != self.source_id
            or raw.stream != self.stream
            or raw.schema_version not in self.schema_versions
        ):
            raise ValueError("Raw source, stream or schema version does not match Screen Time")
        self.validate_raw_key(raw.key)
        payload, kind = decode_segment_envelope(payload)
        records = [] if kind == "tombstones" else parse_segb_bytes(raw, payload, segment_kind=kind)
        return IPhoneScreenTimeBatch(
            records,
            segment_kind=kind,
            parser_version_override=self.parser_version,
        )
