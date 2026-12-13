{{ config(
    materialized='incremental',
    incremental_strategy='delete+insert',
    unique_key=['period_start'],
    indexes=[{'columns': ['period_start'], 'unique': True}],
) }}

-- Grid frequency summarised per half hour. National Grid keeps frequency
-- within 49.8-50.2 Hz in normal operation (the "operational limits").
select
    date_bin('30 minutes', measurement_time, timestamptz '2000-01-01 00:00:00+00') as period_start,
    min(frequency_hz) as min_hz,
    max(frequency_hz) as max_hz,
    round(avg(frequency_hz), 4) as avg_hz,
    count(*) as readings,
    15 * count(*) filter (where frequency_hz < 49.8 or frequency_hz > 50.2)
        as seconds_outside_operational_limits
from {{ ref('silver_frequency') }}
{% if is_incremental() %}
where measurement_time >= (select max(period_start) from {{ this }}) - interval '1 day'
{% endif %}
group by 1
