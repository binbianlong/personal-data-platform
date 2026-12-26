import json
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest

from personal_data_platform.sources.fitbit import runtime
from personal_data_platform.sources.fitbit.lease import FitbitLeaseBusy, acquire_fitbit_lease
from personal_data_platform.sources.fitbit.models import (
    DATE_TYPES,
    HeartRateMinuteSnapshot,
    Notification,
    Window,
)
from tests.integration.fitbit.test_fitbit_acquisition import direct_setup

NOW = datetime(2026, 9, 28, 3, tzinfo=UTC)


@pytest.fixture
def manual_env(monkeypatch, tmp_path):
    runner, api, factory = direct_setup(tmp_path, states=(10,))
    warehouse = factory()
    warehouse.migrate()
    warehouse.close()
    fetch = api.fetch_snapshot

    def daily_records(window, **kwargs):
        captured = fetch(window, **kwargs)
        return replace(
            captured,
            records=tuple(
                replace(record, record_id=window.start.isoformat()) for record in captured.records
            ),
        )

    monkeypatch.setattr(api, "fetch_snapshot", daily_records)
    monkeypatch.setenv("PDP_FITBIT_SUBJECT_KEY", "self")
    monkeypatch.setenv("PDP_FITBIT_PROCESSING_PAUSED", "false")
    monkeypatch.setattr(runtime, "_warehouse", factory)
    monkeypatch.setattr(runtime, "_acquisition_runner", lambda: runner)
    yield SimpleNamespace(runner=runner, api=api, warehouse=factory)


def test_manual_retry_records_first_unfinished_day_and_preserves_committed_data(
    manual_env, monkeypatch, capsys
):
    start = datetime(2026, 10, 1, 15, tzinfo=UTC)
    end = start + timedelta(days=3)
    failed_day = start + timedelta(days=1)
    fetch = manual_env.api.fetch_snapshot

    def partial(window, **kwargs):
        if window.start == failed_day:
            raise TimeoutError("temporary API failure")
        return fetch(window, **kwargs)

    monkeypatch.setattr(manual_env.api, "fetch_snapshot", partial)
    assert runtime.run_sync_from_env(start=start, end=end, data_types=("steps",)) == 1
    first = json.loads(capsys.readouterr().out)
    assert first["completed_scopes"] == 2 and first["failed_scopes"] == 1
    assert first["first_incomplete"]["start"] == str(failed_day)
    warehouse = manual_env.warehouse()
    assert warehouse.query_value("SELECT count(*) FROM base.steps_interval") == 2
    assert {r for r in warehouse.relation_names() if r.startswith("ops.")} == {
        "ops.job_lock",
        "ops.schema_migration",
    }
    assert warehouse.query_value("SELECT count(*) FROM ops.job_lock") == 0
    warehouse.close()

    monkeypatch.setattr(manual_env.api, "fetch_snapshot", fetch)
    assert runtime.run_sync_from_env(start=start, end=end, data_types=("steps",)) == 0
    retry = json.loads(capsys.readouterr().out)
    assert retry["completed_scopes"] == 3 and retry["first_incomplete"] is None
    warehouse = manual_env.warehouse()
    assert warehouse.query_value("SELECT count(*) FROM base.steps_interval") == 3
    assert {r for r in warehouse.relation_names() if r.startswith("ops.")} == {
        "ops.job_lock",
        "ops.schema_migration",
    }
    assert warehouse.query_value("SELECT count(*) FROM ops.job_lock") == 0
    warehouse.close()
    assert runtime.run_sync_from_env(start=start, end=end, data_types=("steps",)) == 0
    warehouse = manual_env.warehouse()
    assert warehouse.query_value("SELECT count(*) FROM base.steps_interval") == 3
    assert manual_env.api.calls[-3:] == [
        Window("steps", start + timedelta(days=i), start + timedelta(days=i + 1)) for i in range(3)
    ]
    warehouse.close()


def test_manual_old_narrow_range_keeps_exact_bounds(manual_env, capsys):
    start = datetime(2020, 1, 2, 1, 23, tzinfo=UTC)
    end = start + timedelta(minutes=2)
    assert runtime.run_sync_from_env(start=start, end=end, data_types=("steps",)) == 0
    assert manual_env.api.calls == [Window("steps", start, end)]
    warehouse = manual_env.warehouse()
    assert warehouse.query_rows("SELECT start_at,end_at FROM base.steps_interval") == [
        (start, start + timedelta(minutes=1))
    ]
    assert warehouse.query_value("SELECT count(*) FROM ops.job_lock") == 0
    assert {r for r in warehouse.relation_names() if r.startswith("ops.")} == {
        "ops.job_lock",
        "ops.schema_migration",
    }
    warehouse.close()


def test_daily_paused_leaves_existing_data_and_shared_owner(manual_env, monkeypatch):
    monkeypatch.setenv("PDP_FITBIT_PROCESSING_PAUSED", "true")
    warehouse = manual_env.warehouse()
    assert acquire_fitbit_lease(warehouse, "daily", lease_seconds=7500)
    try:
        result = runtime.run_daily_repair(
            now=NOW, warehouse=warehouse, lease_owner="daily", timeout_seconds=6000
        )
        assert not result.ok and result.deferred_scopes == 1
        assert manual_env.api.calls == []
        assert warehouse.query_value("SELECT owner_id FROM ops.job_lock") == "daily"
    finally:
        warehouse.close()


def test_manual_busy_does_not_release_competing_owner(manual_env):
    warehouse = manual_env.warehouse()
    assert acquire_fitbit_lease(warehouse, "other", lease_seconds=7500)
    warehouse.close()
    with pytest.raises(FitbitLeaseBusy):
        runtime.run_sync_from_env(start=NOW, end=NOW + timedelta(hours=1), data_types=("steps",))
    assert manual_env.api.calls == []
    warehouse = manual_env.warehouse()
    assert warehouse.query_value("SELECT owner_id FROM ops.job_lock") == "other"
    warehouse.close()


def test_daily_repair_fetches_all_types_using_shared_warehouse_and_owner(tmp_path, monkeypatch):
    now = datetime(2026, 10, 12, 12, tzinfo=UTC)
    runner, api, factory = direct_setup(tmp_path, states=(None,))
    runner.clock = lambda: now

    def heart_rate(window, *, subject_key):
        api.calls.append(window)
        return HeartRateMinuteSnapshot(subject_key, window, now, ())

    monkeypatch.setattr(api, "fetch_heart_rate_minutes", heart_rate, raising=False)
    monkeypatch.setattr(runtime, "_acquisition_runner", lambda: runner)
    monkeypatch.setenv("PDP_FITBIT_PROCESSING_PAUSED", "false")
    monkeypatch.setattr(
        runner, "warehouse_factory", lambda: pytest.fail("daily repair must reuse its warehouse")
    )
    warehouse = factory()
    warehouse.migrate()
    assert acquire_fitbit_lease(warehouse, "daily", lease_seconds=7500)
    try:
        result = runtime.run_daily_repair(
            now=now, warehouse=warehouse, lease_owner="daily", timeout_seconds=6000
        )
        assert result.ok and result.completed_scopes == 32
        assert len(api.calls) == 32 and len(set(api.calls)) == 32
        assert {window.data_type for window in api.calls} == {
            "steps",
            "heart-rate",
            "daily-resting-heart-rate",
            "active-zone-minutes",
            "sleep",
            "daily-heart-rate-variability",
            "heart-rate-variability",
            "daily-respiratory-rate",
            "respiratory-rate-sleep-summary",
            "daily-oxygen-saturation",
            "daily-sleep-temperature-derivations",
            "exercise",
            "daily-vo2-max",
            "sedentary-period",
            "distance",
            "time-in-heart-rate-zone",
        }
        for kind in {window.data_type for window in api.calls}:
            bounds = [
                (window.start, window.end) for window in api.calls if window.data_type == kind
            ]
            if kind in DATE_TYPES:
                assert bounds == [
                    (datetime(2026, 10, 10, tzinfo=UTC), datetime(2026, 10, 11, tzinfo=UTC)),
                    (datetime(2026, 10, 11, tzinfo=UTC), datetime(2026, 10, 12, tzinfo=UTC)),
                ]
            else:
                assert bounds == [
                    (datetime(2026, 10, 9, 15, tzinfo=UTC), datetime(2026, 10, 10, 15, tzinfo=UTC)),
                    (
                        datetime(2026, 10, 10, 15, tzinfo=UTC),
                        datetime(2026, 10, 11, 15, tzinfo=UTC),
                    ),
                ]
        assert {r for r in warehouse.relation_names() if r.startswith("ops.")} == {
            "ops.job_lock",
            "ops.schema_migration",
        }
        assert warehouse.query_value("SELECT owner_id FROM ops.job_lock") == "daily"
    finally:
        warehouse.close()


@pytest.mark.parametrize("mode", ["legacy", "bounded_steps"])
def test_old_notification_still_fetches_its_historical_range(manual_env, mode):
    start = datetime(2020, 1, 2, 15, tzinfo=UTC)
    window = Window("steps", start, start + timedelta(days=1))
    notification = Notification(
        "historical", "self", (window,), start + timedelta(days=2), acquisition_mode=mode
    )
    warehouse = manual_env.warehouse()
    assert acquire_fitbit_lease(warehouse, "daily", lease_seconds=7500)
    try:
        result = manual_env.runner.process_notification(
            notification, warehouse=warehouse, lease_owner="daily", timeout_seconds=6000
        )
        assert result.ok and result.completed_scopes == 1
        assert manual_env.api.calls == [window]
        assert warehouse.query_rows("SELECT start_at,end_at FROM base.steps_interval") == [
            (window.start, window.start + timedelta(minutes=1))
        ]
    finally:
        warehouse.close()


@pytest.mark.parametrize("kind,metric", [("steps", "steps"), ("distance", "distance_meters")])
def test_fill_missing_only_preserves_historical_steps_and_distance(
    manual_env, monkeypatch, capsys, kind, metric
):
    from personal_data_platform.cli import main
    from personal_data_platform.sources.fitbit.models import Record, Snapshot

    minute = timedelta(minutes=1)
    table = f"base.{kind}_interval"
    args = [
        "fitbit",
        "sync",
        "--from",
        NOW.isoformat(),
        "--to",
        (NOW + 5 * minute).isoformat(),
        "--data-type",
        kind,
        "--fill-missing-only",
    ]
    warehouse = manual_env.warehouse()
    warehouse.connection.execute(
        f"""
        insert into {table} ({kind}_interval_id, start_at, end_at, {metric}) values
            ('legacy', ?, ?, 9), ('moving', ?, ?, 12), ('moved', ?, ?, 20)
        """,
        [
            NOW - minute,
            NOW + minute / 2,
            NOW + minute,
            NOW + 2 * minute,
            NOW + 6 * minute,
            NOW + 7 * minute,
        ],
    )
    warehouse.close()

    def record(identity, index, value):
        at = NOW + index * minute
        return Record(kind, identity, at, at, at + minute, value)

    rows = (
        record("covered", 0, 0),  # overlaps legacy interval, different ID
        record("moving", 1, 98),  # revised positive value
        record("moved", 2, 0),  # same ID outside the requested window
        record("new", 3, 0),
        record("extra", 4, 25),  # new nonzero interval
    )
    monkeypatch.setattr(
        manual_env.api,
        "fetch_snapshot",
        lambda window, subject_key: Snapshot(subject_key, window, NOW, rows),
    )
    assert main(args) == 0
    assert main(args) == 0
    rows = ()
    assert main(args) == 0
    entries = [json.loads(line) for line in capsys.readouterr().err.splitlines()]
    summaries = [r["summary"] for r in entries if r.get("event") == "fitbit_acquisition"]
    assert [(s["outcome"], s["submitted_rows"]) for s in summaries] == [
        ("zeros_inserted", 1),
        ("unchanged", 0),
        ("unchanged", 0),
    ]
    assert all(s["accepted_ranges"] == [] for s in summaries)
    warehouse = manual_env.warehouse()
    assert warehouse.query_rows(
        f"select {kind}_interval_id, {metric} from {table} order by start_at"
    ) == [("legacy", 9), ("moving", 12), ("new", 0), ("moved", 20)]
    assert warehouse.query_value("select count(*) from ops.job_lock") == 0
    warehouse.close()


def test_fill_missing_only_classifies_exact_sleep_matches_and_keeps_details(
    manual_env, monkeypatch, capsys
):
    from personal_data_platform.cli import main
    from tests.fitbit_points import fetch_points, sleep_point
    from tests.integration.fitbit.test_fitbit_writer import apply

    point = sleep_point()
    point["sleep"]["metadata"] = {"nap": True}
    fresh = fetch_points("sleep", [point], subject_key="self")
    nap, *details = fresh.records
    # The old export and the current API can disagree on IDs, times and minutes.
    old = replace(nap, is_main_sleep=None)
    stored = (
        old,
        *details,
        replace(old, record_id="legacy"),
        replace(old, record_id="main"),
        replace(old, record_id="changed-time"),
        replace(old, record_id="changed-minutes"),
        replace(old, record_id="classified", is_main_sleep=True),
    )
    warehouse = manual_env.warehouse()
    apply(warehouse, replace(fresh, records=stored))
    original_details = warehouse.query_rows("select * from base.sleep_detail order by 1")
    warehouse.close()
    current = (
        nap,
        replace(nap, record_id="new"),
        replace(nap, record_id="main", is_main_sleep=True),
        replace(nap, record_id="changed-time", end=nap.end + timedelta(minutes=1)),
        replace(nap, record_id="changed-minutes", value=450),
        replace(nap, record_id="classified"),
    )
    monkeypatch.setattr(
        manual_env.api,
        "fetch_snapshot",
        lambda window, subject_key: replace(fresh, records=current),
    )
    args = [
        "fitbit",
        "sync",
        "--from",
        "2026-09-01",
        "--to",
        "2026-09-02",
        "--data-type",
        "sleep",
        "--fill-missing-only",
    ]
    assert main(args) == 0
    assert main(args) == 0
    entries = [json.loads(line) for line in capsys.readouterr().err.splitlines()]
    summaries = [r["summary"] for r in entries if r.get("event") == "fitbit_acquisition"]
    assert [(s["outcome"], s["submitted_rows"]) for s in summaries] == [
        ("sleep_classified", 2),
        ("unchanged", 0),
    ]
    warehouse = manual_env.warehouse()
    assert dict(
        warehouse.query_rows("select sleep_session_id, is_main_sleep from base.sleep_session")
    ) == {
        nap.record_id: False,
        "main": True,
        "legacy": None,
        "changed-time": None,
        "changed-minutes": None,
        "classified": True,
    }
    assert warehouse.query_rows("select * from base.sleep_detail order by 1") == original_details
    warehouse.close()
