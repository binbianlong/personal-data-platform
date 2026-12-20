"""Settings and credentials of one local collector, all named after its source."""

from __future__ import annotations

import math
import os
import re
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path

from personal_data_platform.config import ConfigurationError
from personal_data_platform.storage.factory import WarehouseConfig

from .keychain import env_or_keychain
from .source import ScreenTimeSource

DEFAULT_POLL_SECONDS = "1800"
_DEVICE_KEY = re.compile(r"[0-9a-f]{64}")


@dataclass(frozen=True, slots=True)
class CollectorSettings:
    """Values that may be written to a LaunchAgent; credentials are read separately."""

    sync_db_path: Path
    segment_directory: Path
    state_db_path: Path
    device_keys: frozenset[str]
    poll_seconds: float

    @classmethod
    def from_env(
        cls,
        source: ScreenTimeSource,
        environ: Mapping[str, str] | None = None,
        *,
        require_devices: bool = True,
    ) -> CollectorSettings:
        values = os.environ if environ is None else environ
        library = Path.home() / "Library"

        def path(name: str, default: str) -> Path:
            return Path(values.get(source.env_prefix + name, library / default)).expanduser()

        return cls(
            sync_db_path=path("SYNC_DB_PATH", "Biome/sync/sync.db"),
            segment_directory=path(source.directory_setting, source.default_directory),
            state_db_path=path(
                "STATE_DB_PATH",
                f"Application Support/personal-data-platform/{source.source_id}/collector.db",
            ),
            device_keys=_device_keys(source, values, required=require_devices),
            poll_seconds=_poll_seconds(source, values),
        )


def read_pseudonym_key(source: ScreenTimeSource, environ: Mapping[str, str] | None = None) -> bytes:
    name = source.env_prefix + "PSEUDONYM_KEY_HEX"
    key_hex = env_or_keychain(
        os.environ if environ is None else environ, name, f"{source.command}-pseudonym-key-hex"
    )
    try:
        key = bytes.fromhex(key_hex)
    except ValueError as error:
        raise ConfigurationError(f"{name} must be valid hexadecimal") from error
    if len(key) < 32:
        raise ConfigurationError("the pseudonym key must be at least 32 bytes")
    return key


def read_warehouse_config(source: ScreenTimeSource) -> WarehouseConfig:
    database = os.environ.get("MOTHERDUCK_DATABASE", "").strip()
    if not database:
        raise ConfigurationError("MOTHERDUCK_DATABASE is required")
    token = env_or_keychain(
        os.environ, source.env_prefix + "MOTHERDUCK_TOKEN", f"{source.command}-motherduck-token"
    )
    return WarehouseConfig(database=database, token=token)


def _device_keys(
    source: ScreenTimeSource, values: Mapping[str, str], *, required: bool
) -> frozenset[str]:
    name = source.env_prefix + source.device_setting
    value = values.get(name, "")
    candidates = value.split(",") if source.allows_several_devices else [value]
    keys = frozenset(key.strip() for key in candidates if key.strip())
    if any(_DEVICE_KEY.fullmatch(key) is None for key in keys):
        expected = (
            "lowercase HMAC-SHA-256 keys"
            if source.allows_several_devices
            else "one lowercase HMAC-SHA-256 key"
        )
        raise ConfigurationError(f"{name} must contain {expected}")
    if required and not keys:
        raise ConfigurationError(f"{name} is required")
    return keys


def _poll_seconds(source: ScreenTimeSource, values: Mapping[str, str]) -> float:
    name = source.env_prefix + "POLL_SECONDS"
    try:
        seconds = float(values.get(name, DEFAULT_POLL_SECONDS))
    except ValueError as error:
        raise ConfigurationError(f"{name} must be numeric") from error
    if not math.isfinite(seconds) or seconds < 10:
        raise ConfigurationError(f"{name} must be a finite value of at least 10 seconds")
    return seconds
