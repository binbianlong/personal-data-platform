import pytest

from personal_data_platform.biome.config import CollectorSettings
from personal_data_platform.config import ConfigurationError
from personal_data_platform.sources.mac_screen_time.adapter import MacScreenTimeSource


def test_mac_key_alone_enables_collection_and_uses_local_app_usage_directory(tmp_path) -> None:
    source = MacScreenTimeSource()
    environment = {"PDP_MAC_SCREEN_TIME_DEVICE_KEY": "c" * 64}
    environment["PDP_MAC_SCREEN_TIME_APP_USAGE_LOCAL_DIR"] = str(tmp_path / "AppUsage/local")

    settings = CollectorSettings.from_env(source, environment)
    assert settings.device_keys == {"c" * 64}
    assert settings.segment_directory == tmp_path / "AppUsage/local"

    # This Mac is the only device, so a list is as wrong as an unhashed identifier.
    for invalid in ("raw-mac-identifier", f"{'c' * 64},{'d' * 64}"):
        environment["PDP_MAC_SCREEN_TIME_DEVICE_KEY"] = invalid
        with pytest.raises(ConfigurationError, match="DEVICE_KEY"):
            CollectorSettings.from_env(source, environment)
