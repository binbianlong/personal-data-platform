"""End-to-end separation of observed zeros, missing data and provider defaults."""

from datetime import date

import pytest

from personal_data_platform.dbt_runner import run_dbt
from personal_data_platform.storage.motherduck import Warehouse, WarehouseConfig, connect
from tests.fitbit_points import fetch_points, interval, sleep_point
from tests.integration.fitbit.test_fitbit_writer import apply


@pytest.fixture
def warehouse(tmp_path, monkeypatch, dbt_project):
    database = tmp_path / "fitbit.duckdb"
    config = WarehouseConfig(str(database))
    with connect(config) as connection:
        Warehouse(connection).migrate()
    monkeypatch.setenv("DBT_DUCKDB_PATH", str(database))
    run_dbt(target="local", project_dir=dbt_project, selector="tag:fitbit")
    with connect(config) as connection:
        yield Warehouse(connection)


def test_azm_treats_observed_heart_rate_zone_days_without_azm_as_zero(warehouse):
    warehouse.connection.execute("""
        insert into base.heart_rate_zone_interval
            (heart_rate_zone_interval_id, start_at, end_at, zone)
        values
            ('across', '2026-01-01 23:59:00+09', '2026-01-02 12:00:00+09', 'LIGHT'),
            ('nested', '2026-01-02 01:00:00+09', '2026-01-02 02:00:00+09', 'LIGHT'),
            ('rest',   '2026-01-02 12:00:00+09', '2026-01-03 00:00:00+09', 'LIGHT'),
            ('am',     '2026-01-03 00:00:00+09', '2026-01-03 12:00:00+09', 'LIGHT'),
            ('gap',    '2026-01-03 12:30:00+09', '2026-01-04 00:00:00+09', 'LIGHT'),
            ('long',   '2026-01-04 00:00:00+09', '2026-01-06 00:00:00+09', 'LIGHT'),
            ('active', '2026-01-04 01:01:00+09', '2026-01-04 01:02:00+09', 'MODERATE'),
            ('other',  '2026-01-05 01:01:00+09', '2026-01-05 01:02:00+09', 'NEW_ZONE');
        insert into base.active_zone_interval
            (active_zone_interval_id, start_at, end_at, active_zone_minutes, category)
        values
            ('zero', '2026-01-07 01:00:00+09', '2026-01-07 01:01:00+09', 0, 'peak'),
            ('azm', '2026-01-08 01:00:00+09', '2026-01-08 01:01:00+09', 2, 'cardio')
    """)
    # Jan 6 has neither AZM nor zone observations. Do not manufacture a day.
    assert warehouse.query_rows("""
        select day(activity_date), active_zone_minutes, fat_burn_azm_minutes,
               cardio_azm_minutes, peak_azm_minutes, unspecified_azm_minutes,
               interval_part_count, has_prorated_intervals
        from marts.daily_active_zone order by activity_date
    """) == [
        (1, 0, 0, 0, 0, 0, 0, False),
        (2, 0, 0, 0, 0, 0, 0, False),
        (3, 0, 0, 0, 0, 0, 0, False),
        (4, 0, 0, 0, 0, 0, 0, False),
        (5, 0, 0, 0, 0, 0, 0, False),
        (7, 0, 0, 0, 0, 0, 1, False),
        (8, 2, 0, 2, 0, 0, 1, False),
    ]
    warehouse.connection.execute("""
        insert into base.active_zone_interval
            (active_zone_interval_id, start_at, end_at, active_zone_minutes, category)
        values ('late', '2026-01-02 23:59:00+09','2026-01-03 00:01:00+09',4,'cardio')
    """)
    assert warehouse.query_rows("""
        select active_zone_minutes, cardio_azm_minutes, interval_part_count, has_prorated_intervals
        from marts.daily_active_zone where day(activity_date) in (2, 3)
    """) == [(2, 2, 1, True), (2, 2, 1, True)]


def test_omitted_main_sleep_flag_counts_secondary_sleep_in_nap_minutes(warehouse):
    main = sleep_point()
    main["sleep"]["metadata"] = {"mainSleep": True, "nap": True}
    main["sleep"]["summary"]["minutesToFallAsleep"] = "0"
    secondary = {
        "dataPointName": "users/synthetic-user/dataTypes/sleep/dataPoints/secondary",
        "sleep": {
            "interval": interval("2026-09-01T05:00:00Z", "2026-09-01T08:30:00Z"),
            "metadata": {"stagesStatus": "SUCCEEDED", "processed": True},
            "summary": {"minutesAsleep": "185"},
        },
    }
    query = "select sleep_date, sleep_minutes, nap_minutes, sleep_latency_minutes from marts.daily_sleep"
    apply(warehouse, fetch_points("sleep", [main]))
    assert warehouse.query_rows(query) == [(date(2026, 9, 1), 470, 0, None)]
    snapshot = fetch_points("sleep", [main, secondary])
    apply(warehouse, snapshot)
    assert apply(warehouse, snapshot).outcome == "unchanged"
    assert warehouse.query_rows(query) == [(date(2026, 9, 1), 470, 185, None)]
    assert (
        warehouse.query_value(
            "select sleep_latency_minutes from base.sleep_session where is_main_sleep"
        )
        == 0
    )
    assert (
        warehouse.query_value(
            "select is_main_sleep from base.sleep_session where sleep_session_id = 'secondary'"
        )
        is False
    )
    main["sleep"]["summary"]["minutesToFallAsleep"] = "8"
    apply(warehouse, fetch_points("sleep", [main, secondary]))
    assert warehouse.query_rows(query) == [(date(2026, 9, 1), 470, 185, 8)]


def test_analysis_excludes_suspect_values_without_losing_source_or_valid_zeros(warehouse):
    warehouse.connection.execute("""
        insert into base.health_daily (
            source_date, hrv_rmssd_ms, deep_sleep_hrv_rmssd_ms, non_rem_heart_rate_bpm,
            hrv_entropy, respiratory_rate_breaths_per_minute, spo2_standard_deviation_percent,
            baseline_skin_temperature_celsius, relative_nightly_stddev_30d_celsius
        ) values
            ('2026-01-01', 0, 0, 0, 0, 0, 0, 'NaN', 'NaN'),
            ('2026-01-02', 0, 41, 56, 0, 13, 0.5, 32, 0);
        insert into base.sleep_respiratory_summary (
            respiratory_summary_id, sample_at, full_breaths_per_minute, full_standard_deviation,
            full_signal_to_noise, deep_breaths_per_minute, deep_standard_deviation,
            deep_signal_to_noise, rem_breaths_per_minute
        ) values ('sample', '2026-01-01 06:00:00+09', 0, 0, 0, 12, 0, 0, 0)
    """)
    assert warehouse.query_rows("""
        select hrv_rmssd_ms, deep_sleep_hrv_rmssd_ms, non_rem_heart_rate_bpm,
               hrv_entropy, respiratory_rate_breaths_per_minute, spo2_standard_deviation_percent,
               baseline_skin_temperature_celsius, relative_nightly_stddev_30d_celsius
        from marts.daily_health order by source_date
    """) == [(None, None, None, None, None, 0, None, None), (None, 41, 56, 0, 13, 0.5, 32, 0)]
    assert warehouse.query_rows("""
        select full_breaths_per_minute, full_standard_deviation, full_signal_to_noise,
               deep_breaths_per_minute, deep_standard_deviation, deep_signal_to_noise,
               rem_breaths_per_minute, light_breaths_per_minute
        from marts.sleep_respiratory_summary
    """) == [(None, None, None, 12, 0, 0, None, None)]
    assert (
        warehouse.query_value("select full_breaths_per_minute from base.sleep_respiratory_summary")
        == 0
    )
    assert warehouse.query_value("select count(*) from base.health_daily where hrv_rmssd_ms=0") == 2
