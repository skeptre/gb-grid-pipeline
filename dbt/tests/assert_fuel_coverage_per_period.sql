{{ config(severity='warn') }}
-- Every half hour should report as many fuel types as the day does. The
-- expected number is the most fuel types seen in one half hour of this UK
-- day or of the day before. This catches a half hour with only WIND in it,
-- and a fuel type that is missing for a whole day.
-- Blind spot: a fuel type missing two days in a row is flagged on the
-- first day only, because the second day's "day before" is already short.
-- Today is skipped (still in progress), and so is anything before
-- var('period_check_start') (default: the last 8 days). per_period starts
-- one day earlier, so the first day has a "day before" to compare with.
with per_period as (
    select settlement_date, settlement_period, count(*) as fuel_types_reported
    from {{ ref('silver_generation_by_fuel') }}
    where settlement_date >= {{ period_check_start() }} - 1
      and settlement_date < {{ uk_today() }}
    group by settlement_date, settlement_period
),

per_day as (
    select settlement_date, max(fuel_types_reported) as most_fuel_types
    from per_period
    group by settlement_date
)

select
    p.settlement_date,
    p.settlement_period,
    p.fuel_types_reported,
    greatest(d.most_fuel_types, coalesce(y.most_fuel_types, 0)) as fuel_types_expected
from per_period as p
join per_day as d on d.settlement_date = p.settlement_date
left join per_day as y on y.settlement_date = p.settlement_date - 1
where p.settlement_date >= {{ period_check_start() }}
  and p.fuel_types_reported < greatest(d.most_fuel_types, coalesce(y.most_fuel_types, 0))
