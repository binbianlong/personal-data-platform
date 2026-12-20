"""The iPhone and Mac sources share code, but no name that identifies their state."""

import plistlib
from pathlib import Path

import pytest

from personal_data_platform.biome import config
from personal_data_platform.biome.config import CollectorSettings
from personal_data_platform.biome.launchd import LaunchAgentSettings, build_launch_agent
from personal_data_platform.sources.iphone_screen_time.adapter import IPhoneScreenTimeSource
from personal_data_platform.sources.mac_screen_time.adapter import MacScreenTimeSource

SOURCES = [
    (IPhoneScreenTimeSource(), "iphone_screen_time", "app-in-focus", "DEVICE_ALLOWLIST"),
    (MacScreenTimeSource(), "mac_screen_time", "app-usage", "DEVICE_KEY"),
]
each_source = pytest.mark.parametrize("source,source_id,stream,device_setting", SOURCES)


@each_source
def test_settings_are_read_only_from_the_sources_own_names(
    source, source_id, stream, device_setting
):
    settings = CollectorSettings.from_env(
        source, {f"PDP_{source_id.upper()}_{device_setting}": "a" * 64}
    )
    assert settings.state_db_path == (
        Path.home() / f"Library/Application Support/personal-data-platform/{source_id}/collector.db"
    )
    assert settings.device_keys == {"a" * 64}
    assert settings.poll_seconds == 1800


@each_source
def test_names_already_used_on_the_mac_do_not_change(
    source, source_id, stream, device_setting, tmp_path, monkeypatch
):
    """Renaming one of these would orphan a stored credential or a loaded LaunchAgent."""
    name = {"iphone_screen_time": "iphone-screen-time", "mac_screen_time": "mac-screen-time"}[
        source_id
    ]
    read = []

    def credential(_environ, variable, account):
        read.append((variable, account))
        return "11" * 32

    monkeypatch.setattr(config, "env_or_keychain", credential)
    monkeypatch.setenv("MOTHERDUCK_DATABASE", "synthetic")
    config.read_pseudonym_key(source)
    config.read_warehouse_config(source)
    prefix = f"PDP_{source_id.upper()}_"
    assert read == [
        (prefix + "PSEUDONYM_KEY_HEX", f"{name}-pseudonym-key-hex"),
        (prefix + "MOTHERDUCK_TOKEN", f"{name}-motherduck-token"),
    ]

    (tmp_path / "pyproject.toml").write_text("[project]\nname='test'\n")
    agent = plistlib.loads(
        build_launch_agent(
            LaunchAgentSettings.from_env(
                source,
                project_root=tmp_path,
                log_directory=tmp_path,
                environ={"MOTHERDUCK_DATABASE": "synthetic", prefix + device_setting: "a" * 64},
            )
        )
    )
    assert agent["Label"] == f"com.personal-data-platform.{name}-collector"
    assert agent["ProgramArguments"][3:] == [name, "collect", "--watch"]
    assert Path(agent["StandardOutPath"]).name == f"{name}-collector.stdout.log"


@each_source
def test_source_adapter_accepts_only_its_own_raw_keys(source, source_id, stream, device_setting):
    assert (source.source_id, source.stream) == (source_id, stream)
    key = (
        f"raw/{source_id}/v2/{'a' * 64}/{stream}/{'b' * 64}/"
        f"20260827T010203456789Z/{'c' * 64}.segb.gz"
    )
    source.validate_raw_key(key)
    (counterpart,) = {"iphone_screen_time", "mac_screen_time"} - {source_id}
    for foreign in (key.replace(source_id, counterpart), key.replace("/v2/", "/v3/")):
        with pytest.raises(ValueError, match="invalid Screen Time"):
            source.validate_raw_key(foreign)
    with pytest.raises(ValueError, match="unsupported source stream"):
        source.validate_raw_key(key.replace(f"/{stream}/", "/other-stream/"))
