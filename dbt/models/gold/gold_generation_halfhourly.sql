{{ config(
    materialized='incremental',
    incremental_strategy='delete+insert',
    unique_key=['settlement_date', 'settlement_period'],
    indexes=[{'columns': ['settlement_date', 'settlement_period'], 'unique': True}],
) }}

-- One row per half hour: the generation mix and demand.
-- total_generation_mw counts generators only. Interconnectors (imports and
-- exports) and pumped storage are flows, so they are shown on their own.
-- Note: this is transmission-metered generation. Most solar is connected to
-- local networks and is not in FUELHH, so shares are "of metered generation".
with generation as (
    select *
    from {{ ref('int_generation_by_fuel') }}
    {% if is_incremental() %}
    where settlement_date >= (select max(settlement_date) from {{ this }}) - {{ var('gold_lookback_days') }}
    {% endif %}
),

per_period as (
    select
        settlement_date,
        settlement_period,
        min(start_time) as start_time,
        sum(generation_mw) filter (where not is_flow) as total_generation_mw,
        coalesce(sum(generation_mw) filter (where category = 'interconnector'), 0) as net_imports_mw,
        coalesce(sum(generation_mw) filter (where category = 'storage'), 0) as pumped_storage_mw,
        coalesce(sum(generation_mw) filter (where fuel_type = 'WIND'), 0) as wind_mw,
        coalesce(sum(generation_mw) filter (where fuel_type = 'NUCLEAR'), 0) as nuclear_mw,
        coalesce(sum(generation_mw) filter (where fuel_type in ('CCGT', 'OCGT')), 0) as gas_mw,
        coalesce(sum(generation_mw) filter (where is_renewable), 0) as renewable_mw,
        count(*) as fuel_types_reported
    from generation
    group by settlement_date, settlement_period
)

select
    p.settlement_date,
    p.settlement_period,
    p.start_time,
    p.total_generation_mw,
    p.net_imports_mw,
    p.pumped_storage_mw,
    p.wind_mw,
    p.nuclear_mw,
    p.gas_mw,
    p.renewable_mw,
    round(100.0 * p.renewable_mw / nullif(p.total_generation_mw, 0), 1) as renewable_share_pct,
    round(100.0 * p.wind_mw / nullif(p.total_generation_mw, 0), 1) as wind_share_pct,
    d.demand_mw,
    p.fuel_types_reported
from per_period as p
left join {{ ref('silver_demand') }} as d
    on d.settlement_date = p.settlement_date
    and d.settlement_period = p.settlement_period
