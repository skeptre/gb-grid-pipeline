{{ config(
    materialized='incremental',
    incremental_strategy='delete+insert',
    unique_key=['forecast_for_date', 'horizon_bucket'],
    indexes=[{'columns': ['forecast_for_date', 'horizon_bucket'], 'unique': True}],
) }}

-- How good were the wind forecasts? Each hourly forecast is compared with
-- the metered wind output for that hour (the mean of its two half hours),
-- grouped by how far ahead the forecast was made.
with actual_hourly as (
    select
        date_trunc('hour', start_time) as hour_start,
        avg(generation_mw) as actual_mw,
        count(*) as half_hours
    from {{ ref('int_generation_by_fuel') }}
    where fuel_type = 'WIND'
    group by 1
),

paired as (
    select
        {{ uk_date('f.start_time') }} as forecast_for_date,
        case
            when f.horizon_hours < 6 then '0-6h'
            when f.horizon_hours < 12 then '6-12h'
            when f.horizon_hours < 24 then '12-24h'
            else '24h+'
        end as horizon_bucket,
        f.generation_mw - a.actual_mw as error_mw
    from {{ ref('silver_wind_forecast') }} as f
    join actual_hourly as a
        on a.hour_start = f.start_time
        and a.half_hours = 2  -- only complete hours
    where f.horizon_hours >= 0  -- forecasts made before the hour began
    {% if is_incremental() %}
    and {{ uk_date('f.start_time') }} >= (select max(forecast_for_date) from {{ this }}) - {{ var('gold_lookback_days') }}
    {% endif %}
)

select
    forecast_for_date,
    horizon_bucket,
    count(*) as forecasts,
    round(avg(abs(error_mw)), 1) as mae_mw,
    round(avg(error_mw), 1) as bias_mw
from paired
group by forecast_for_date, horizon_bucket
