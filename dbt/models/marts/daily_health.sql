{{ config(tags=['fitbit']) }}

-- Keep the provider's numbers in base. Exclude ambiguous zeros from averages.
select * replace (
    nullif(hrv_rmssd_ms, 0) as hrv_rmssd_ms,
    nullif(deep_sleep_hrv_rmssd_ms, 0) as deep_sleep_hrv_rmssd_ms,
    nullif(non_rem_heart_rate_bpm, 0) as non_rem_heart_rate_bpm,
    case
        when hrv_rmssd_ms = 0 and deep_sleep_hrv_rmssd_ms = 0
            and non_rem_heart_rate_bpm = 0 and hrv_entropy = 0 then null
        else hrv_entropy
    end as hrv_entropy,
    nullif(respiratory_rate_breaths_per_minute, 0) as respiratory_rate_breaths_per_minute,
    case when isfinite(baseline_skin_temperature_celsius)
        then baseline_skin_temperature_celsius end as baseline_skin_temperature_celsius,
    case when isfinite(relative_nightly_stddev_30d_celsius)
        then relative_nightly_stddev_30d_celsius end as relative_nightly_stddev_30d_celsius
)
from {{ source('base', 'health_daily').include(database=false) }}
