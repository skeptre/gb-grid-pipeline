{{ config(severity='warn') }}
-- Demand should be above 0 in every half hour of a finished day. A missing
-- value (the newest period can be empty for a while) or a 0 gives a warning
-- and the day shows is_complete = false in gold_daily_summary.
-- Today is skipped (still in progress), and so is anything before
-- var('period_check_start') (default: the last 8 days).
select settlement_date, settlement_period, demand_mw
from {{ ref('silver_demand') }}
where settlement_date >= {{ period_check_start() }}
  and settlement_date < {{ uk_today() }}
  and (demand_mw is null or demand_mw <= 0)
