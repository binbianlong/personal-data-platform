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
), zones as (
    select
        start_at at time zone 'Asia/Tokyo' as started,
        end_at at time zone 'Asia/Tokyo' as ended,
        zone
    from {{ source('base', 'heart_rate_zone_interval').include(database=false) }}
), coverage as (
    -- Duplicates and overlapping observations must not compensate for a gap.
    select
        g.day, z.*,
        max(ended) over (
            partition by g.day order by started, ended
            rows between unbounded preceding and 1 preceding
        ) as previous_end
    from zones z
    cross join lateral generate_series(
        date_trunc('day', started),
        date_trunc('day', ended - interval '1 microsecond'),
        interval '1 day'
    ) g(day)
    where not exists (select 1 from totals t where t.activity_date = g.day::date)
), missing_azm as (
    select
        day::date as activity_date,
        case when bool_and(upper(zone) = 'LIGHT')
            and bool_and(started <= coalesce(previous_end, day))
            and max(ended) >= day + interval '1 day'
        then 0::double end as inferred_minutes
    from coverage
    group by day
)

select * from totals
union all
select
    activity_date,
    inferred_minutes as active_zone_minutes,
    inferred_minutes as fat_burn_azm_minutes,
    inferred_minutes as cardio_azm_minutes,
    inferred_minutes as peak_azm_minutes,
    inferred_minutes as unspecified_azm_minutes,
    0::bigint as interval_part_count,
    false as has_prorated_intervals
from missing_azm
