import importlib
import importlib.util

import pytest


@pytest.mark.parametrize(
    "source_id,device_setting",
    [("iphone_screen_time", "DEVICE_ALLOWLIST"), ("mac_screen_time", "DEVICE_KEY")],
)
def test_independent_configuration_does_not_read_counterpart_settings(
    source_id, device_setting, tmp_path
):
    assert importlib.util.find_spec(f"personal_data_platform.sources.{source_id}") is not None
    module = importlib.import_module(f"personal_data_platform.sources.{source_id}.config")
    prefix = f"PDP_{source_id.upper()}_"
    config = module.CollectorConfig.from_env(
        {prefix + "PSEUDONYM_KEY_HEX": "11" * 32, prefix + device_setting: "a" * 64}
    )
    assert config.state_db_path.name == "collector.db"
    assert config.state_db_path.parent.name == source_id
    assert config.poll_seconds == 1800


@pytest.mark.parametrize(
    "source_id,adapter_name,stream",
    [
        ("iphone_screen_time", "IPhoneScreenTimeSource", "app-in-focus"),
        ("mac_screen_time", "MacScreenTimeSource", "app-usage"),
    ],
)
def test_source_adapter_accepts_only_its_own_raw_keys(source_id, adapter_name, stream):
    assert importlib.util.find_spec(f"personal_data_platform.sources.{source_id}") is not None
    adapter = getattr(
        importlib.import_module(f"personal_data_platform.sources.{source_id}.adapter"), adapter_name
    )()
    assert adapter.source_id == source_id
    assert adapter.stream == stream
    key = (
        f"raw/{source_id}/v2/{'a' * 64}/{stream}/{'b' * 64}/"
        f"20260827T010203456789Z/{'c' * 64}.segb.gz"
    )
    adapter.validate_raw_key(key)
    (counterpart,) = {"iphone_screen_time", "mac_screen_time"} - {source_id}
    for foreign in (key.replace(source_id, counterpart), key.replace("/v2/", "/v3/")):
        with pytest.raises(ValueError, match="invalid Screen Time"):
            adapter.validate_raw_key(foreign)
