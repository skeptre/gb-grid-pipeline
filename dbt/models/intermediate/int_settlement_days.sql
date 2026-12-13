-- Every settlement date with data, and how many half hours it should have:
-- 46 when the UK clocks go forward, 50 when they go back, 48 otherwise.
with days as (
    select settlement_date from {{ ref('silver_generation_by_fuel') }}
    union
    select settlement_date from {{ ref('silver_demand') }}
)
select
    settlement_date,
    {{ expected_periods('settlement_date') }} as expected_periods
from days
