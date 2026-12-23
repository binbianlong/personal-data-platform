{{ config(tags=['fitbit']) }}

-- A missing full-sleep rate does not invalidate a stage with its own measurement.
select * replace (
    {% for stage in ['full', 'deep', 'light', 'rem'] %}
    nullif({{ stage }}_breaths_per_minute, 0) as {{ stage }}_breaths_per_minute,
    case when {{ stage }}_breaths_per_minute > 0
        then {{ stage }}_standard_deviation end as {{ stage }}_standard_deviation,
    case when {{ stage }}_breaths_per_minute > 0
        then {{ stage }}_signal_to_noise end as {{ stage }}_signal_to_noise{% if not loop.last %},{% endif %}
    {% endfor %}
)
from {{ source('base', 'sleep_respiratory_summary').include(database=false) }}
