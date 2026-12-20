"""Daily outcomes live in JSON logs and retain context on every exit path."""

import json
import logging
from datetime import datetime, timedelta
from types import SimpleNamespace

import pytest

from personal_data_platform.daily import job
from personal_data_platform.loader import reconciliation
from personal_data_platform.logging_config import configure_logging
from personal_data_platform.sources.fitbit import lease, runtime
from personal_data_platform.sources.fitbit.acquisition import AcquisitionSummary
from personal_data_platform.sources.fitbit.models import Window
from personal_data_platform.sources.registry import get_source
from personal_data_platform.storage.motherduck import Warehouse, WarehouseConfig, connect
from personal_data_platform.storage.warehouse import WarehouseConnectionError

# What breaks, and the stage the terminal event reports for it.
FAILED_STAGES = {
    "urls": "startup",
    "config": "startup",
    "open": "startup",
    "migrate": "migration",
    "acquire": "fitbit",
    "busy": None,
    "busy-owntracks": "owntracks",
    "fitbit": "fitbit",
    "fitbit-exception": "fitbit",
    "fitbit-connection": "fitbit",
    "release": "fitbit",
    "owntracks": "owntracks",
    "owntracks-exception": "owntracks",
    "missing-relation": "iphone_screen_time",
    "relation-query": "iphone_screen_time",
    "steps_heatmap": None,
    "heartbeat": "heartbeat",
    "close": "close",
    "none": None,
}


@pytest.mark.parametrize("failure", FAILED_STAGES)
def test_daily_terminal_event_includes_all_available_outcomes(monkeypatch, capfd, failure):
    configure_logging()
    monkeypatch.setenv("MOTHERDUCK_DATABASE", "test")
    monkeypatch.setenv("PDP_PROFILE_BUCKET", "profile")
    monkeypatch.setenv("PDP_HEARTBEAT_CONFIG", '{"daily":"https://example.test/daily"}')
    warehouse = Warehouse(connect(WarehouseConfig(":memory:")))
    warehouse.migrate()
    for source in (get_source("iphone_screen_time"), get_source("mac_screen_time")):
        for relation in source.required_relations:
            if relation.startswith("marts."):
                warehouse.connection.execute(f"CREATE VIEW {relation} AS SELECT 1 AS value")
    phases, pings = [], []

    def broken(*a, **kw):
        raise RuntimeError("injected failure")

    def run_stage(name):
        phases.append(name)
        if failure == name + "-exception":
            broken()
        return failure not in (name, "busy-" + name)

    monkeypatch.setattr(job, "open_warehouse", lambda config=None: warehouse)
    monkeypatch.setattr(warehouse, "close", lambda: None)

    def repair(*, now, warehouse, lease_owner, timeout_seconds):
        lease.require_fitbit_lease(warehouse, lease_owner)
        if failure == "fitbit-connection":
            warehouse.connection_usable = False
            raise WarehouseConnectionError("injected connection failure")
        if run_stage("fitbit"):
            return AcquisitionSummary(completed_scopes=1)
        incomplete = Window("steps", now - timedelta(hours=1), now)
        return AcquisitionSummary(failed_scopes=1, first_incomplete=incomplete)

    monkeypatch.setattr(runtime, "run_daily_repair", repair)

    def reconcile(repository, warehouse, *, source, deadline):
        expected = "competitor" if failure.startswith("busy") else None
        assert warehouse.query_value("SELECT owner_id FROM ops.job_lock") == expected
        return SimpleNamespace(ok=run_stage("owntracks"), details={"raw_object_count": 3})

    monkeypatch.setattr(reconciliation, "reconcile_raw", reconcile)
    monkeypatch.setattr(type(get_source("owntracks")), "repository_from_env", lambda _: object())
    monkeypatch.setattr(job, "publish_http_heartbeat", lambda *a: pings.append(a))

    def publish_steps(current_warehouse, target_date, bucket, *, timeout):
        assert current_warehouse is warehouse and bucket == "profile" and timeout > 0
        assert target_date.isoformat()
        phases.append("steps_heatmap")
        if failure == "steps_heatmap":
            broken()

    monkeypatch.setattr(job.profile_steps, "publish", publish_steps)

    if failure == "close":
        monkeypatch.setattr(warehouse, "close", broken)
    if failure == "urls":
        monkeypatch.setattr(job, "daily_heartbeat_urls", broken)
    if failure == "config":
        monkeypatch.delenv("MOTHERDUCK_DATABASE")
    if failure == "open":
        monkeypatch.setattr(job, "open_warehouse", broken)
    if failure == "migrate":
        monkeypatch.setattr(warehouse, "migrate", broken)
    if failure == "acquire":
        monkeypatch.setattr(lease, "acquire_fitbit_lease", broken)
    if failure.startswith("busy"):
        lease.acquire_fitbit_lease(warehouse, "competitor", lease_seconds=7500)
    if failure == "missing-relation":
        warehouse.connection.execute("DROP VIEW marts.daily_iphone_screen_time_total")
    if failure == "relation-query":
        warehouse.connection.execute(
            "CREATE OR REPLACE VIEW marts.daily_iphone_screen_time_total AS SELECT 1 WHERE CAST('bad' AS INTEGER)>0"
        )
    if failure == "heartbeat":
        monkeypatch.setattr(job, "publish_http_heartbeat", broken)
    if failure == "release":
        monkeypatch.setattr(lease, "release_fitbit_lease", broken)
    try:
        result = job.run_daily_from_env()
        assert result == int(failure not in {"none", "busy", "steps_heatmap"})
        entries = [json.loads(line) for line in capfd.readouterr().err.splitlines()]
        events = [entry for entry in entries if entry.get("event") == "reconciliation"]
        assert [entry["status"] for entry in events] == [
            "running",
            "succeeded"
            if failure in {"none", "steps_heatmap"}
            else "deferred"
            if failure == "busy"
            else "failed",
        ]
        assert events[0]["severity"] == "INFO"
        assert events[-1]["severity"] == (
            "INFO" if failure in {"none", "busy", "steps_heatmap"} else "ERROR"
        )
        summary = events[-1]["summary"]
        assert "dbt" not in summary
        assert summary["run_id"] == events[0]["summary"]["run_id"]
        assert summary["target_date"] and summary["started_at"] and summary["completed_at"]
        assert summary["failed_stage"] == FAILED_STAGES[failure]
        if "owntracks" in phases and failure != "owntracks-exception":
            assert summary["owntracks"] == {
                "raw_object_count": 3,
                "missing_relations": [],
                "failed_relation_queries": [],
            }
        if failure in {"fitbit", "owntracks"}:
            # A source that reports a failure does not keep the remaining sources from running.
            assert phases == ["fitbit", "owntracks"]
            for source_id in ("iphone_screen_time", "mac_screen_time"):
                assert summary[source_id]["missing_relations"] == []
        if failure == "fitbit":
            assert summary["fitbit"]["failed_scopes"] == 1
            assert datetime.fromisoformat(summary["fitbit"]["first_incomplete"]["end"])
        if failure in {"fitbit-exception", "fitbit-connection"}:
            assert "owntracks" not in phases
        if failure in {"missing-relation", "relation-query"}:
            relation = "marts.daily_iphone_screen_time_total"
            missing, failed = (
                ([relation], []) if failure == "missing-relation" else ([], [relation])
            )
            assert summary["iphone_screen_time"] == {
                "collector_liveness": "local_logs",
                "missing_relations": missing,
                "failed_relation_queries": failed,
            }
            assert summary["mac_screen_time"]["missing_relations"] == []
        if failure in {"none", "steps_heatmap"}:
            # The heartbeat precedes the decorative profile image and survives its failure.
            assert summary["steps_heatmap"] == (
                "failed" if failure == "steps_heatmap" else "published"
            )
        assert len(pings) == int(failure in {"none", "close", "steps_heatmap"})
        assert {r for r in warehouse.relation_names() if r.startswith("ops.")} == {
            "ops.job_lock",
            "ops.schema_migration",
        }
        if failure == "none":
            # A repeated same-day run performs its fixed repair again without a checkpoint.
            assert job.run_daily_from_env() == 0
            assert phases == ["fitbit", "owntracks", "steps_heatmap"] * 2
        if failure.startswith("busy"):
            assert phases == ["owntracks"]
            assert summary["fitbit"] == {"status": "deferred", "reason": "lease_busy"}
            for source_id in ("iphone_screen_time", "mac_screen_time"):
                assert summary[source_id]["missing_relations"] == []
            assert warehouse.query_value("SELECT owner_id FROM ops.job_lock") == "competitor"
    finally:
        warehouse.connection.close()


def test_relation_inventory_ignores_other_attached_databases():
    warehouse = Warehouse(connect(WarehouseConfig(":memory:")))
    try:
        warehouse.migrate()
        warehouse.connection.execute("ATTACH ':memory:' AS unrelated")
        warehouse.connection.execute("CREATE SCHEMA unrelated.marts")
        warehouse.connection.execute("CREATE VIEW unrelated.marts.foreign_view AS SELECT 1")
        assert "marts.foreign_view" not in warehouse.relation_names()
    finally:
        warehouse.close()


@pytest.mark.parametrize("level", ["DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"])
@pytest.mark.parametrize("outcome", ["none", "busy", "fitbit"])
def test_daily_execution_history_is_independent_of_detail_log_level(
    monkeypatch, capfd, level, outcome
):
    monkeypatch.setenv("LOG_LEVEL", level)
    test_daily_terminal_event_includes_all_available_outcomes(monkeypatch, capfd, outcome)
    # Required events do not lower the configured level for ordinary messages.
    assert logging.getLogger("personal_data_platform.daily").getEffectiveLevel() == getattr(
        logging, level
    )
    logging.getLogger("personal_data_platform.daily").info("ordinary detail")
    assert ("ordinary detail" in capfd.readouterr().err) == (level in {"DEBUG", "INFO"})
