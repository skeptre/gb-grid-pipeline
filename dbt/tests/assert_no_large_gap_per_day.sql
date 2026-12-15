-- A source that is missing more than var('max_missing_periods_per_day')
-- half hours on one finished UK day has lost real data: the run fails.
-- A smaller gap only warns (assert_expected_periods_per_day).
-- Only the last var('large_gap_check_days') finished UK days are checked
-- (default 2). If Elexon never fills an older gap, it stays a warning
-- instead of failing every run for a week.
with counted as (
    select 'fuelhh' as source, settlement_date, count(distinct settlement_period) as periods_present
    from {{ ref('silver_generation_by_fuel') }}
    group by settlement_date
    union all
    select 'demand', settlement_date, count(distinct settlement_period)
    from {{ ref('silver_demand') }}
    group by settlement_date
)

select c.source, c.settlement_date, c.periods_present, d.expected_periods
from counted as c
join {{ ref('int_settlement_days') }} as d on d.settlement_date = c.settlement_date
where c.settlement_date >= {{ large_gap_check_start() }}
  and c.settlement_date < {{ uk_today() }}
  and d.expected_periods - c.periods_present > {{ var('max_missing_periods_per_day') }}
