-- Each of the last var('missing_day_check_days') complete days (default 7)
-- must have some data. Catches a whole day that never arrived, which the
-- period-count test cannot see. Set the var to 0 to switch it off (CI does).
with days as (
    select generate_series(
        {{ uk_today() }} - {{ var('missing_day_check_days') }},
        {{ uk_today() }} - 1,
        interval '1 day'
    )::date as settlement_date
    where {{ var('missing_day_check_days') }} > 0
),

sources as (
    select 'fuelhh' as source union all select 'demand'
)

select s.source, d.settlement_date
from days as d
cross join sources as s
where not exists (
    select 1 from {{ ref('silver_generation_by_fuel') }} as g
    where s.source = 'fuelhh' and g.settlement_date = d.settlement_date
)
and not exists (
    select 1 from {{ ref('silver_demand') }} as m
    where s.source = 'demand' and m.settlement_date = d.settlement_date
)
