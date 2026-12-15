{{ config(
    materialized='incremental',
    incremental_strategy='delete+insert',
    unique_key=['forecast_date', 'region_id'],
    indexes=[{'columns': ['forecast_date', 'region_id'], 'unique': True}],
) }}

-- Forecast carbon intensity per region per UK day. Future days change on
-- every run as forecasts are updated, so the look-back starts 5 days before
-- the latest day already built (the forecast reaches about 4 days ahead).
select
    {{ uk_date('period_start') }} as forecast_date,
    region_id,
    max(region_name) as region_name,
    bool_or(is_aggregate) as is_aggregate,
    round(avg(forecast_gco2_kwh), 1) as avg_gco2_kwh,
    min(forecast_gco2_kwh) as min_gco2_kwh,
    max(forecast_gco2_kwh) as max_gco2_kwh,
    count(*) as half_hours
from {{ ref('silver_carbon_regional') }}
{% if is_incremental() %}
where {{ uk_date('period_start') }} >= (select max(forecast_date) from {{ this }}) - 5
{% endif %}
group by 1, 2
