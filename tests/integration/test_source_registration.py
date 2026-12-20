"""Adding one class to the registry connects a source to the CLI, dbt and the daily job."""

import json

import pytest

from personal_data_platform import dbt_runner
from personal_data_platform.cli import main
from personal_data_platform.daily import job
from personal_data_platform.sources import registry
from personal_data_platform.sources.contracts import DailyResult
from personal_data_platform.storage.motherduck import Warehouse, WarehouseConfig, connect


class SyntheticSource:
    source_id = "synthetic"
    stream = "sample"
    dbt_selector = "tag:synthetic"
    required_relations = ("base.synthetic_event",)

    def add_command(self, commands):
        command = commands.add_parser("synthetic")
        command.add_argument("--status", type=int)
        command.set_defaults(run=lambda args: args.status)

    def run_daily(self, run):
        with run.warehouse.transaction("synthetic write", deadline=run.deadline) as connection:
            connection.execute("INSERT INTO base.synthetic_event VALUES (?)", [run.run_id])
        return DailyResult("succeeded", {"rows": 1})


@pytest.fixture
def warehouse(monkeypatch):
    value = Warehouse(connect(WarehouseConfig(":memory:")))
    value.migrate()
    value.connection.execute("CREATE TABLE base.synthetic_event (event_id VARCHAR PRIMARY KEY)")
    monkeypatch.setattr(value, "close", lambda: None)
    monkeypatch.setattr(registry, "_SOURCES", (SyntheticSource,))
    for module in (job, dbt_runner):
        monkeypatch.setattr(module, "open_warehouse", lambda config: value)
    monkeypatch.setenv("MOTHERDUCK_DATABASE", "test")
    monkeypatch.setenv("PDP_HEARTBEAT_CONFIG", '{"daily":"https://example.test/daily"}')
    monkeypatch.delenv("PDP_PROFILE_BUCKET", raising=False)
    yield value
    value.connection.close()


@pytest.fixture
def pings(monkeypatch):
    sent = []
    monkeypatch.setattr(job, "publish_http_heartbeat", lambda *args: sent.append(args))
    return sent


def daily_summary(capfd):
    entries = [json.loads(line) for line in capfd.readouterr().err.splitlines()]
    return [entry for entry in entries if entry.get("event") == "reconciliation"][-1]["summary"]


def test_registered_source_gets_its_command_models_and_daily_run(
    warehouse, pings, monkeypatch, capfd
):
    selectors = []
    monkeypatch.setattr(dbt_runner, "run_dbt", lambda **kw: selectors.append(kw["selector"]))

    assert main(["synthetic", "--status", "3"]) == 3
    assert main(["dbt", "--source", "synthetic", "--stream", "sample"]) == 0
    assert selectors == ["tag:synthetic"]

    assert main(["reconciliation"]) == 0
    assert daily_summary(capfd)["synthetic"] == {
        "rows": 1,
        "missing_relations": [],
        "failed_relation_queries": [],
    }
    assert warehouse.query_value("SELECT count(*) FROM base.synthetic_event") == 1
    assert len(pings) == 1


def test_daily_job_checks_the_relations_a_registered_source_declares(
    warehouse, pings, monkeypatch, capfd
):
    monkeypatch.setattr(
        SyntheticSource, "required_relations", ("base.synthetic_event", "marts.synthetic_daily")
    )

    assert main(["reconciliation"]) == 1
    summary = daily_summary(capfd)
    assert summary["failed_stage"] == "synthetic"
    assert summary["synthetic"]["missing_relations"] == ["marts.synthetic_daily"]
    assert pings == []
