{{ config(
    materialized='incremental',
    incremental_strategy='delete+insert',
    unique_key=['settlement_date'],
    indexes=[{'columns': ['settlement_date'], 'unique': True}],
) }}

-- One row per UK settlement day: is the day complete, how much was
-- generated, how windy, peak demand, GB carbon intensity, frequency events.
-- A day is complete when every half hour is there, reports as many fuel
-- types as the day (or the day before) had at most, and has demand above 0.
with halfhours as (
    select *
    from {{ ref('gold_generation_halfhourly') }}
    {% if is_incremental() %}
    where settlement_date >= (select max(settlement_date) from {{ this }}) - {{ var('gold_lookback_days') }}
    {% endif %}
),

-- The most fuel types in one half hour of each day. On incremental runs it
-- starts one day before the look-back, so the first day has a day before.
day_fuels as (
    select settlement_date, max(fuel_types_reported) as most_fuel_types
    from {{ ref('gold_generation_halfhourly') }}
    {% if is_incremental() %}
    where settlement_date >= (select max(settlement_date) from {{ this }}) - {{ var('gold_lookback_days') }} - 1
    {% endif %}
    group by settlement_date
),

expected_fuels as (
    select
        t.settlement_date,
        greatest(t.most_fuel_types, coalesce(y.most_fuel_types, 0)) as fuel_types_expected
    from day_fuels as t
    left join day_fuels as y on y.settlement_date = t.settlement_date - 1
),

generation as (
    select
        h.settlement_date,
        count(*) as periods_present,
        count(*) filter (
            where h.fuel_types_reported >= e.fuel_types_expected and h.demand_mw > 0
        ) as periods_complete,
        round(sum(h.total_generation_mw) * 0.5) as generated_mwh,
        round(100.0 * sum(h.wind_mw) / nullif(sum(h.total_generation_mw), 0), 1) as wind_share_pct,
        round(100.0 * sum(h.renewable_mw) / nullif(sum(h.total_generation_mw), 0), 1) as renewable_share_pct,
        max(h.demand_mw) as peak_demand_mw,
        min(h.demand_mw) as min_demand_mw
    from halfhours as h
    join expected_fuels as e on e.settlement_date = h.settlement_date
    group by h.settlement_date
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
    g.periods_complete = d.expected_periods as is_complete,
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
