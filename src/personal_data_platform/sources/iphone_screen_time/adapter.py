"""iPhone Screen Time: App.InFocus segments that iCloud syncs to this Mac."""

from __future__ import annotations

from pathlib import Path

from personal_data_platform.biome.parser import DecodedScreenTimeEvent
from personal_data_platform.biome.source import ScreenTimeSource

from .collector import APP_IN_FOCUS_STREAM, BiomeScreenTimeSource
from .payloads import decode_app_in_focus_payload


class IPhoneScreenTimeSource(ScreenTimeSource):
    source_id = "iphone_screen_time"
    stream = APP_IN_FOCUS_STREAM
    parser_version = "app-in-focus-v2"
    dbt_selector = "tag:iphone_screen_time"
    required_relations: tuple[str, ...] = (
        "base.iphone_screen_time_event",
        "marts.iphone_screen_time_interval",
        "marts.daily_iphone_screen_time_total",
    )
    label = "iPhone"
    directory_setting = "APP_IN_FOCUS_REMOTE_DIR"
    default_directory = "Biome/streams/restricted/App.InFocus/remote"
    device_setting = "DEVICE_ALLOWLIST"
    allows_several_devices = True

    def segment_source(self, sync_db_path: Path, directory: Path) -> BiomeScreenTimeSource:
        return BiomeScreenTimeSource(sync_db_path=sync_db_path, remote_dir=directory)

    def decode_event(self, payload: bytes) -> DecodedScreenTimeEvent:
        return DecodedScreenTimeEvent(**decode_app_in_focus_payload(payload))
