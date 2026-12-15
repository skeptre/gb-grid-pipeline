"""dbt edge cases: where the big-gap check starts and stops, demand of 0, the
day before in incremental runs, clock-change days in the gold look-back, and a
UK day that is still in progress.

Data in the first group is dated relative to the UK today, and dbt runs with
its default settings (vars '{}'), like production. Slow: several dbt calls each.
"""
from datetime import UTC, date, datetime, timedelta
from zoneinfo import ZoneInfo

import pytest

from gridpipe.ingest import start_run
from gridpipe.load import load_batch
from gridpipe.sources import SOURCES
from gridpipe.timeutil import period_start_utc, periods_in_day, to_utc_z
from tests.helpers import dbt_run, summer_payloads
from tests.test_dbt import statuses

pytest.importorskip('dbt.cli.main')

FETCHED = datetime(2026, 12, 10, 1, 0, tzinfo=UTC)
FUELS = ('WIND', 'CCGT', 'NUCLEAR')
ALL_GOLD = ['+gold_daily_summary', '+gold_carbon_regional_daily', '+gold_wind_forecast_error']


def uk_today() -> date:
    return datetime.now(ZoneInfo('Europe/London')).date()


def make_days(first, days, *, drop_fuelhh=None, drop_demand=None, fuels=None, demand=None):
    """FUELHH and demand payloads for `days` UK days from `first`.

    drop_fuelhh, drop_demand: {date: set of periods with no record}.
    fuels: {date: function(period) -> fuel types in that half hour}.
    demand: {(date, period): initialDemandOutturn}; the default is 30000.
    """
    drop_fuelhh, drop_demand = drop_fuelhh or {}, drop_demand or {}
    fuels, demand = fuels or {}, demand or {}
    fuelhh, demand_rows = [], []
    for offset in range(days):
        day = first + timedelta(days=offset)
        for period in range(1, periods_in_day(day) + 1):
            start = period_start_utc(day, period)
            published = to_utc_z(start + timedelta(minutes=30))
            if period not in drop_fuelhh.get(day, ()):
                for fuel in fuels[day](period) if day in fuels else FUELS:
                    fuelhh.append({
                        'dataset': 'FUELHH', 'publishTime': published, 'startTime': to_utc_z(start),
                        'settlementDate': day.isoformat(), 'settlementPeriod': period,
                        'fuelType': fuel, 'generation': 1000,
                    })
            if period not in drop_demand.get(day, ()):
                demand_rows.append({
                    'publishTime': published, 'startTime': to_utc_z(start),
                    'settlementDate': day.isoformat(), 'settlementPeriod': period,
                    'initialDemandOutturn': demand.get((day, period), 30000),
                    'initialTransmissionSystemDemandOutturn': 25000,
                })
    return {'data': fuelhh}, {'data': demand_rows}


def load(db_conn, **payloads):
    run_id = start_run(db_conn, 'manual')
    for name, payload in payloads.items():
        source = SOURCES[name]
        load_batch(db_conn, source, run_id, None, f'{name}-edge', 'sha', 200,
                   source.parse(payload), fetched_at=FETCHED)


def summary(db_conn):
    return dict(db_conn.execute(
        'SELECT settlement_date, is_complete FROM gold.gold_daily_summary ORDER BY 1'
    ).fetchall())


def gate_statuses(result):
    return {k: v for k, v in statuses(result).items() if k.startswith('assert')}


# ------------------------------------------------ big gap boundaries, production settings

@pytest.mark.parametrize('age, source, missing, fails', [
    (1, 'fuelhh', 4, False),
    (1, 'fuelhh', 5, True),
    (1, 'demand', 4, False),
    (1, 'demand', 5, True),
    (2, 'fuelhh', 5, True),     # the 2nd last finished UK day is still checked
    (3, 'fuelhh', 5, False),    # the 3rd is not: it only warns
])
def test_big_gap_boundaries_with_production_settings(db_conn, age, source, missing, fails):
    today = uk_today()
    target = today - timedelta(days=age)
    drop = {target: set(range(10, 10 + missing))}
    kwargs = {'drop_fuelhh': drop} if source == 'fuelhh' else {'drop_demand': drop}
    fuelhh, demand = make_days(today - timedelta(days=9), 9, **kwargs)  # D-9 .. D-1
    load(db_conn, fuelhh=fuelhh, demand=demand)

    result = dbt_run('build', '--select', '+gold_daily_summary', vars='{}')

    found = statuses(result)
    assert result.success is (not fails)
    if fails:
        assert found['assert_no_large_gap_per_day'] == 'fail'
        assert found['gold_daily_summary'] == 'skipped'
    else:
        assert found['assert_no_large_gap_per_day'] == 'pass'
        assert found['assert_expected_periods_per_day'] == 'warn'
        assert found['gold_daily_summary'] == 'success'
        assert summary(db_conn)[target] is False


def test_a_source_with_no_rows_on_a_finished_day_fails_another_check(db_conn):
    # The big-gap check only sees days that have some rows. A day with none
    # is caught by assert_no_missing_recent_days instead.
    today = uk_today()
    yesterday = today - timedelta(days=1)
    fuelhh, demand = make_days(today - timedelta(days=9), 9,
                               drop_demand={yesterday: set(range(1, 51))})
    load(db_conn, fuelhh=fuelhh, demand=demand)

    result = dbt_run('build', '--select', '+gold_daily_summary', vars='{}')

    found = statuses(result)
    assert not result.success
    assert found['assert_no_missing_recent_days'] == 'fail'
    assert found.get('assert_no_large_gap_per_day') != 'fail'
    assert db_conn.execute(
        'SELECT source, settlement_date FROM dq_failures.assert_no_missing_recent_days'
    ).fetchall() == [('demand', yesterday)]


# ------------------------------------------------ a day that is not finished

def test_the_day_in_progress_is_not_judged(db_conn):
    today = uk_today()
    fuelhh, demand = make_days(
        today - timedelta(days=9), 10,
        drop_fuelhh={today: set(range(11, 51))},
        drop_demand={today: set(range(11, 51))},
        demand={(today, 3): 0},
        fuels={today: lambda period: ('WIND',)},
    )
    load(db_conn, fuelhh=fuelhh, demand=demand)

    result = dbt_run('build', '--select', '+gold_daily_summary', vars='{}')

    assert result.success
    assert gate_statuses(result) == {
        'assert_expected_periods_per_day': 'pass',
        'assert_no_large_gap_per_day': 'pass',
        'assert_fuel_coverage_per_period': 'pass',
        'assert_demand_present_per_period': 'pass',
        'assert_no_missing_recent_days': 'pass',
    }


# ------------------------------------------------ the day before

def test_the_oldest_lookback_day_keeps_its_day_before(db_conn):
    # 1-10 Dec. The gold look-back is 7 days, so the incremental run starts at
    # 3 Dec. 3 Dec only has WIND and 2 Dec had two fuel types, so 3 Dec must
    # stay incomplete: its day before is outside the look-back but still read.
    third = date(2026, 12, 3)
    fuelhh, demand = make_days(date(2026, 12, 1), 10, fuels={
        day: (lambda period: ('WIND',)) if day == third else (lambda period: ('WIND', 'CCGT'))
        for day in (date(2026, 12, 1) + timedelta(days=n) for n in range(10))
    })
    load(db_conn, fuelhh=fuelhh, demand=demand)

    assert dbt_run('build', '--select', '+gold_daily_summary').success      # full
    full = summary(db_conn)
    assert dbt_run('build', '--select', '+gold_daily_summary').success      # incremental
    incremental = summary(db_conn)

    assert full[third] is False
    assert incremental == full


def test_fuel_coverage_compares_with_the_day_before(db_conn):
    # 1 Dec: 3 fuel types. 2 Dec and 3 Dec: 2 fuel types in every half hour.
    # 2 Dec is flagged (expected 3). 3 Dec is not: its day before only had 2.
    # That is the documented blind spot.
    two = lambda period: FUELS[:2]  # noqa: E731
    fuelhh, demand = make_days(date(2026, 12, 1), 3, fuels={
        date(2026, 12, 2): two, date(2026, 12, 3): two})
    load(db_conn, fuelhh=fuelhh, demand=demand)

    result = dbt_run('build', '--select', '+gold_daily_summary')

    assert result.success
    assert statuses(result)['assert_fuel_coverage_per_period'] == 'warn'
    assert db_conn.execute(
        'SELECT settlement_date::text, count(*), min(fuel_types_reported), '
        'min(fuel_types_expected) FROM dq_failures.assert_fuel_coverage_per_period GROUP BY 1'
    ).fetchall() == [('2026-12-02', 48, 2, 3)]
    assert summary(db_conn) == {
        date(2026, 12, 1): True, date(2026, 12, 2): False, date(2026, 12, 3): True}


# ------------------------------------------------ clock changes in the gold look-back

@pytest.mark.parametrize('first, days', [
    (date(2026, 3, 22), 13),    # last day 3 Apr: carbon look-back starts 29 Mar (46 half hours)
    (date(2026, 3, 22), 15),    # last day 5 Apr: wind look-back starts 29 Mar
    (date(2026, 10, 20), 11),   # last day 30 Oct: carbon look-back starts 25 Oct (50 half hours)
    (date(2026, 10, 20), 13),   # last day 1 Nov: wind look-back starts 25 Oct
])
def test_gold_lookback_on_a_clock_change_day(db_conn, monkeypatch, first, days):
    monkeypatch.setenv('PGTZ', 'UTC')
    carbon, fuelhh, windfor = summer_payloads(first, days)
    load(db_conn, carbon_regional=carbon, fuelhh=fuelhh, windfor=windfor)

    assert dbt_run('build', '--select', *ALL_GOLD).success      # full
    assert dbt_run('build', '--select', *ALL_GOLD).success      # incremental

    expected_days = [first + timedelta(days=n) for n in range(days)]
    carbon_days = db_conn.execute(
        'SELECT forecast_date, half_hours FROM gold.gold_carbon_regional_daily '
        'WHERE region_id = 18 ORDER BY 1').fetchall()
    wind_days = db_conn.execute(
        "SELECT forecast_for_date, forecasts FROM gold.gold_wind_forecast_error "
        "WHERE horizon_bucket = '0-6h' ORDER BY 1").fetchall()
    assert carbon_days == [(d, periods_in_day(d)) for d in expected_days]
    assert wind_days == [(d, periods_in_day(d) // 2) for d in expected_days]
