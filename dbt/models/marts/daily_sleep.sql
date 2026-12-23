{{ config(
    tags=['fitbit'],
    post_hook='drop view if exists {{ this.include(database=false, identifier=false) }}.daily_life'
) }}

with sleep_sessions as (
    select
        (end_at at time zone 'Asia/Tokyo')::date as sleep_date,
        sleep_session_id,
        start_at,
        end_at,
        sleep_minutes,
        awake_minutes,
        sleep_latency_minutes,
        is_main_sleep
    from {{ source('base', 'sleep_session').include(database=false) }}
), main_sleep as (
    select *
    from sleep_sessions
    where is_main_sleep is true
    qualify row_number() over (
        partition by sleep_date
        order by sleep_minutes desc nulls last, end_at desc, sleep_session_id
    ) = 1
), daily as (
    select
        sleep_date,
        case
            when bool_or(is_main_sleep is null) then null
            when bool_and(is_main_sleep) then 0
            when bool_or(not is_main_sleep and sleep_minutes is null) then null
            else sum(sleep_minutes) filter (where not is_main_sleep)
        end as nap_minutes
    from sleep_sessions
    group by sleep_date
)

select
    sleep_date,
    main_sleep.sleep_session_id,
    main_sleep.start_at,
    main_sleep.end_at,
    main_sleep.sleep_minutes,
    main_sleep.awake_minutes,
    daily.nap_minutes,
    nullif(main_sleep.sleep_latency_minutes, 0) as sleep_latency_minutes
from daily
left join main_sleep using (sleep_date)
