{{ config(severity='warn') }}
-- Every recent settlement day should have exactly the right number of half
-- hours: 46 on the day the clocks go forward, 50 when they go back, 48
-- otherwise. A missing or extra period gives a warning and the day shows
-- is_complete = false in gold_daily_summary. The run does not fail here:
-- assert_no_large_gap_per_day fails it when too many half hours are missing.
-- Today is skipped (still in progress), and so is anything before
-- var('period_check_start') (default: the last 8 days).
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
where c.settlement_date >= {{ period_check_start() }}
  and c.settlement_date < {{ uk_today() }}
  and c.periods_present <> d.expected_periods
