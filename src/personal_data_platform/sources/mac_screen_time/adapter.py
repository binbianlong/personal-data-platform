"""Mac Screen Time: the AppUsage segments of this Mac itself."""

from __future__ import annotations

import argparse
import json
from pathlib import Path

from personal_data_platform.biome.parser import UNIX_TO_CF_SECONDS, DecodedScreenTimeEvent
from personal_data_platform.biome.source import ScreenTimeSource
from personal_data_platform.sources.contracts import Commands

from .collector import APP_USAGE_STREAM, BiomeMacAppUsageSource
from .payloads import decode_mac_app_usage_payload


class MacScreenTimeSource(ScreenTimeSource):
    source_id = "mac_screen_time"
    stream = APP_USAGE_STREAM
    parser_version = "app-usage-v1"
    dbt_selector = "tag:mac_screen_time"
    required_relations: tuple[str, ...] = (
        "base.mac_screen_time_event",
        "marts.mac_screen_time_interval",
        "marts.daily_mac_screen_time_total",
    )
    label = "Mac"
    directory_setting = "APP_USAGE_LOCAL_DIR"
    default_directory = "Biome/streams/restricted/ScreenTime.AppUsage/local"
    device_setting = "DEVICE_KEY"
    allows_several_devices = False

    def segment_source(self, sync_db_path: Path, directory: Path) -> BiomeMacAppUsageSource:
        return BiomeMacAppUsageSource(sync_db_path=sync_db_path, local_dir=directory)

    def decode_event(self, payload: bytes) -> DecodedScreenTimeEvent:
        decoded = decode_mac_app_usage_payload(payload)
        return DecodedScreenTimeEvent(
            in_foreground=decoded["in_foreground"],
            cf_absolute_time=decoded["unix_time"] - UNIX_TO_CF_SECONDS,
            event_at=decoded["event_at"],
            bundle_id=decoded["bundle_id"],
            unknown_field_count=decoded["unknown_field_count"],
        )

    def add_extra_commands(self, commands: Commands) -> None:
        inspect = commands.add_parser(
            "inspect-mac", help="inspect completed local Mac AppUsage segments without saving them"
        )
        inspect.set_defaults(run=_run_inspect)
        inspect.add_argument("--directory", type=Path)


def _run_inspect(args: argparse.Namespace) -> int:
    from .mac_inspection import inspect_mac_directory

    directory = args.directory or Path.home() / "Library" / MacScreenTimeSource.default_directory
    print(json.dumps(inspect_mac_directory(directory), ensure_ascii=False, sort_keys=True))
    return 0
