{{ config(tags=['fitbit']) }}

with parts as (
    select
        g.day::date as activity_date,
        lower(i.category) as category,
        i.active_zone_minutes * epoch(
            least(i.end_at, (g.day + interval '1 day') at time zone 'Asia/Tokyo')
            - greatest(i.start_at, g.day at time zone 'Asia/Tokyo')
        ) / epoch(i.end_at - i.start_at) as part_value,
        (i.start_at at time zone 'Asia/Tokyo')::date
            != ((i.end_at - interval '1 microsecond') at time zone 'Asia/Tokyo')::date as prorated
    from {{ source('base', 'active_zone_interval').include(database=false) }} i
    cross join lateral generate_series(
        date_trunc('day', i.start_at at time zone 'Asia/Tokyo'),
        date_trunc('day', (i.end_at - interval '1 microsecond') at time zone 'Asia/Tokyo'),
        interval '1 day'
    ) g(day)
), totals as (
    select
        activity_date,
        sum(part_value) as active_zone_minutes,
        sum(case when category = 'fat_burn' then part_value else 0 end) as fat_burn_azm_minutes,
        sum(case when category = 'cardio' then part_value else 0 end) as cardio_azm_minutes,
        sum(case when category = 'peak' then part_value else 0 end) as peak_azm_minutes,
        sum(case when category in ('fat_burn', 'cardio', 'peak') then 0 else part_value end) as unspecified_azm_minutes,
        count(*) as interval_part_count,
        bool_or(prorated) as has_prorated_intervals
    from parts
    group by activity_date
), observed_days as (
    select distinct g.day::date as activity_date
    from {{ source('base', 'heart_rate_zone_interval').include(database=false) }} z
    cross join lateral generate_series(
        date_trunc('day', z.start_at at time zone 'Asia/Tokyo'),
        date_trunc('day', (z.end_at - interval '1 microsecond') at time zone 'Asia/Tokyo'),
        interval '1 day'
    ) g(day)
    where not exists (select 1 from totals t where t.activity_date = g.day::date)
)

select * from totals
union all
select
    activity_date,
    0::double as active_zone_minutes,
    0::double as fat_burn_azm_minutes,
    0::double as cardio_azm_minutes,
    0::double as peak_azm_minutes,
    0::double as unspecified_azm_minutes,
    0::bigint as interval_part_count,
    false as has_prorated_intervals
from observed_days
