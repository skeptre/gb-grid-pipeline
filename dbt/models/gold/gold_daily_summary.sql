{{ config(
    materialized='incremental',
    incremental_strategy='delete+insert',
    unique_key=['settlement_date'],
    indexes=[{'columns': ['settlement_date'], 'unique': True}],
) }}

-- One row per UK settlement day: is the day complete, how much was
-- generated, how windy, peak demand, GB carbon intensity, frequency events.
with halfhours as (
    select *
    from {{ ref('gold_generation_halfhourly') }}
    {% if is_incremental() %}
    where settlement_date >= (select max(settlement_date) from {{ this }}) - {{ var('gold_lookback_days') }}
    {% endif %}
),

generation as (
    select
        settlement_date,
        count(*) as periods_present,
        round(sum(total_generation_mw) * 0.5) as generated_mwh,
        round(100.0 * sum(wind_mw) / nullif(sum(total_generation_mw), 0), 1) as wind_share_pct,
        round(100.0 * sum(renewable_mw) / nullif(sum(total_generation_mw), 0), 1) as renewable_share_pct,
        max(demand_mw) as peak_demand_mw,
        min(demand_mw) as min_demand_mw
    from halfhours
    group by settlement_date
),

carbon as (
    select
        {{ uk_date('period_start') }} as settlement_date,
        round(avg(forecast_gco2_kwh), 1) as avg_gb_carbon_gco2_kwh
    from {{ ref('silver_carbon_regional') }}
    where region_id = 18  -- GB as a whole
    group by 1
),

frequency as (
    select
        {{ uk_date('measurement_time') }} as settlement_date,
        15 * count(*) filter (where frequency_hz < 49.8 or frequency_hz > 50.2)
            as seconds_outside_operational_limits
    from {{ ref('silver_frequency') }}
    group by 1
)

select
    g.settlement_date,
    g.periods_present,
    d.expected_periods as periods_expected,
    g.periods_present = d.expected_periods as is_complete,
    g.generated_mwh,
    g.wind_share_pct,
    g.renewable_share_pct,
    g.peak_demand_mw,
    g.min_demand_mw,
    c.avg_gb_carbon_gco2_kwh,
    f.seconds_outside_operational_limits
from generation as g
join {{ ref('int_settlement_days') }} as d on d.settlement_date = g.settlement_date
left join carbon as c on c.settlement_date = g.settlement_date
left join frequency as f on f.settlement_date = g.settlement_date
