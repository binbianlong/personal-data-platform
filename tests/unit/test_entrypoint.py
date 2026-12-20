import json
import sqlite3
import sys
import types
from pathlib import Path

import pytest

from personal_data_platform import cli
from personal_data_platform.entrypoint import main


def test_runtime_exception_returns_nonzero(monkeypatch, capsys) -> None:
    def fail(_args):
        raise RuntimeError("synthetic failure")

    monkeypatch.setattr(cli, "_dispatch", fail)

    assert main(["loader"]) == 1
    assert "error: synthetic failure" in capsys.readouterr().err


def test_runtime_exception_log_keeps_location_without_message(monkeypatch, capsys) -> None:
    def fail(_args):
        try:
            raise KeyError("secret-value")
        except KeyError as error:
            raise RuntimeError("wrapped secret-value") from error

    monkeypatch.setattr(cli, "_dispatch", fail)

    assert main(["loader"]) == 1
    lines = capsys.readouterr().err.splitlines()
    entry = json.loads(lines[0])
    assert (entry["severity"], entry["message"]) == ("ERROR", "pdp loader failed")
    assert "secret-value" not in entry["exception"]
    assert "KeyError" in entry["exception"] and entry["exception"].endswith("RuntimeError")
    assert "in fail" in entry["exception"]
    assert lines[1:] == ["error: wrapped secret-value"]


def test_invalid_log_level_fails_before_running_the_job(monkeypatch, capsys) -> None:
    monkeypatch.setenv("LOG_LEVEL", "bad-level")
    monkeypatch.setattr(cli, "_dispatch", lambda _args: pytest.fail("job must not start"))

    assert main(["reconciliation"]) == 1
    lines = capsys.readouterr().err.splitlines()
    assert json.loads(lines[0])["exception"].endswith("ValueError")
    assert lines[1:] == ["error: LOG_LEVEL must be a standard logging level"]


def test_collection_exception_group_prints_stream_and_nested_cause(monkeypatch, capsys) -> None:
    def fail(_args):
        raise ExceptionGroup(
            "Screen Time collection failed",
            [RuntimeError("app-usage: synthetic upload failure")],
        )

    monkeypatch.setattr(cli, "_dispatch", fail)
    assert main(["iphone-screen-time", "collect", "--once"]) == 1
    assert "app-usage: synthetic upload failure" in capsys.readouterr().err


def test_devices_still_lists_iphone_when_local_mac_row_is_missing(
    tmp_path: Path, monkeypatch, capsys
) -> None:
    sync_db = tmp_path / "sync.db"
    with sqlite3.connect(sync_db) as connection:
        connection.execute(
            "CREATE TABLE DevicePeer (device_identifier TEXT, name TEXT, model TEXT, platform INT, me INT)"
        )
        connection.execute("INSERT INTO DevicePeer VALUES ('phone', 'Phone', 'P', 2, 0)")
    prefix = "PDP_IPHONE_SCREEN_TIME_"
    monkeypatch.setenv(prefix + "SYNC_DB_PATH", str(sync_db))
    monkeypatch.setenv(prefix + "APP_IN_FOCUS_REMOTE_DIR", str(tmp_path / "remote"))
    monkeypatch.setenv(prefix + "STATE_DB_PATH", str(tmp_path / "state.db"))
    monkeypatch.setenv(prefix + "PSEUDONYM_KEY_HEX", "11" * 32)
    monkeypatch.delenv(prefix + "DEVICE_ALLOWLIST", raising=False)

    assert main(["iphone-screen-time", "devices"]) == 0
    output = capsys.readouterr()
    assert '"platform": "ios"' in output.out
    assert output.err == ""


def test_loader_command_lazily_calls_job(monkeypatch) -> None:
    calls = []
    fake_module = types.ModuleType("personal_data_platform.sources.owntracks.loader")

    def run_loader_from_env(*, prefix=None, reprocess=False) -> int:
        assert (prefix, reprocess) == (None, False)
        calls.append("loader")
        return 0

    fake_module.run_loader_from_env = run_loader_from_env
    monkeypatch.setitem(sys.modules, "personal_data_platform.sources.owntracks.loader", fake_module)

    assert main(["loader"]) == 0
    assert calls == ["loader"]


@pytest.mark.parametrize("command", [["loader"], ["rebuild", "--dry-run"]])
@pytest.mark.parametrize(
    "args", [["--source", "owntracks"], ["--stream", "location"], ["--all-streams"]]
)
def test_owntracks_raw_commands_reject_source_scope_options(command, args) -> None:
    with pytest.raises(SystemExit) as error:
        cli.build_parser().parse_args([*command, *args])
    assert error.value.code == 2


def test_dbt_command_lazily_calls_job(monkeypatch) -> None:
    calls = []
    fake_module = types.ModuleType("personal_data_platform.dbt_runner")

    def run_dbt_from_env(*, source_id=None, stream=None) -> int:
        assert (source_id, stream) == (None, None)
        calls.append("dbt")
        return 0

    fake_module.run_dbt_from_env = run_dbt_from_env
    monkeypatch.setitem(sys.modules, "personal_data_platform.dbt_runner", fake_module)

    assert main(["dbt"]) == 0
    assert calls == ["dbt"]


@pytest.mark.parametrize(
    ("command", "module_name", "function_name"),
    [
        (
            "reconciliation",
            "personal_data_platform.daily.job",
            "run_daily_from_env",
        ),
        ("preflight", "personal_data_platform.preflight", "run_preflight_from_env"),
    ],
)
def test_operational_command_lazily_calls_job(
    monkeypatch,
    command: str,
    module_name: str,
    function_name: str,
) -> None:
    calls = []
    fake_module = types.ModuleType(module_name)

    def run_job(**kwargs) -> int:
        assert kwargs == {}
        calls.append(command)
        return 0

    setattr(fake_module, function_name, run_job)
    monkeypatch.setitem(sys.modules, module_name, fake_module)

    assert main([command]) == 0
    assert calls == [command]


@pytest.mark.parametrize(
    "args", [["--source", "iphone_screen_time"], ["--stream", "app-usage"], ["--all-streams"]]
)
def test_daily_command_rejects_scope_options(args):
    with pytest.raises(SystemExit) as error:
        cli.build_parser().parse_args(["reconciliation", *args])
    assert error.value.code == 2


def test_rebuild_passes_selected_mode(monkeypatch) -> None:
    calls = []
    fake_module = types.ModuleType("personal_data_platform.recovery.rebuild")

    def run_rebuild_from_env(
        *,
        dry_run: bool,
        target_db: str | None,
        allow_partial_history: bool,
    ) -> int:
        calls.append((dry_run, target_db, allow_partial_history))
        return 0

    fake_module.run_rebuild_from_env = run_rebuild_from_env
    monkeypatch.setitem(sys.modules, "personal_data_platform.recovery.rebuild", fake_module)

    assert main(["rebuild", "--dry-run"]) == 0
    assert calls == [(True, None, False)]

    assert main(["rebuild", "--target-db", "scratch", "--allow-partial-history"]) == 0
    assert calls[-1] == (False, "scratch", True)


def test_dbt_passes_explicit_source_and_stream(monkeypatch):
    calls = []
    fake = types.ModuleType("personal_data_platform.dbt_runner")

    def run_job(**kwargs):
        calls.append(kwargs)
        return 0

    fake.run_dbt_from_env = run_job
    monkeypatch.setitem(sys.modules, "personal_data_platform.dbt_runner", fake)
    assert main(["dbt", "--source", "synthetic", "--stream", "daily"]) == 0
    assert calls == [{"source_id": "synthetic", "stream": "daily"}]


def test_unknown_source_is_rejected_before_cloud_access(monkeypatch, capsys):
    from personal_data_platform import dbt_runner

    monkeypatch.setattr(dbt_runner, "open_warehouse", lambda *a: pytest.fail("cloud accessed"))
    assert main(["dbt", "--source", "unknown"]) == 1
    assert "unsupported source" in capsys.readouterr().err


def test_loader_explicit_reprocess_keeps_selected_raw_prefix(monkeypatch):
    calls = []
    fake_module = types.ModuleType("personal_data_platform.sources.owntracks.loader")
    fake_module.run_loader_from_env = lambda **kwargs: calls.append(kwargs) or 0
    monkeypatch.setitem(sys.modules, "personal_data_platform.sources.owntracks.loader", fake_module)
    prefix = "raw/owntracks/v1/" + "a" * 64 + "/location/2026/10/"
    assert main(["loader", "--prefix", prefix, "--reprocess"]) == 0
    assert calls == [{"prefix": prefix, "reprocess": True}]
