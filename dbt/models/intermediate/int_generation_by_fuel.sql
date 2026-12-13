-- Silver generation plus what each fuel type is (from the fuel_types seed).
-- A view, so a change to the seed applies to all history at once.
-- A fuel type missing from the seed still flows through: names starting
-- INT are treated as interconnectors, anything else as "other".
select
    g.settlement_date,
    g.settlement_period,
    g.start_time,
    g.fuel_type,
    g.generation_mw,
    coalesce(f.category,
             case when g.fuel_type like 'INT%' then 'interconnector' else 'other' end) as category,
    coalesce(f.is_flow, g.fuel_type like 'INT%') as is_flow,
    coalesce(f.is_renewable, false) as is_renewable,
    f.fuel_type is not null as is_known_fuel,
    g._bronze_id
from {{ ref('silver_generation_by_fuel') }} as g
left join {{ ref('fuel_types') }} as f on f.fuel_type = g.fuel_type
