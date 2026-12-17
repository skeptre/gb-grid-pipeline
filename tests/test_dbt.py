"""dbt on top of bronze: revisions reach silver and gold, a small gap warns
and a big one fails the run, and gold keeps whole UK days in summer.

Runs dbt in-process against the test database. Slower than the other tests
(a few seconds per dbt call).
"""
import json
from datetime import date, timedelta
from pathlib import Path

import pytest

from gridpipe.config import Settings
from gridpipe.ingest import replay, start_run
from gridpipe.load import load_batch
from gridpipe.sources import SOURCES
from gridpipe.timeutil import london_midnight_utc, period_start_utc, periods_in_day, to_utc_z
from tests.conftest import FIXTURES

dbt_main = pytest.importorskip('dbt.cli.main')

PROJECT = Path(__file__).resolve().parents[1] / 'dbt'
VARS = '{period_check_start: "2026-01-01", missing_day_check_days: 0}'


def dbt_run(*args: str, vars: str = VARS):
    return dbt_main.dbtRunner().invoke(
        [*args, '--project-dir', str(PROJECT), '--profiles-dir', str(PROJECT), '--vars', vars,
         '--quiet']
    )


def dbt(*args: str) -> bool:
    return dbt_run(*args).success


def statuses(result) -> dict[str, str]:
    """dbt node name -> 'pass', 'warn', 'fail', 'success', 'skipped', ..."""
    return {r.node.name: getattr(r.status, 'value', str(r.status)) for r in result.result.results}


def wind_period_1(conn):
    return conn.execute(
        "SELECT generation_mw FROM silver.silver_generation_by_fuel "
        "WHERE settlement_date = '2026-12-09' AND settlement_period = 1 AND fuel_type = 'WIND'"
    ).fetchone()[0]


@pytest.fixture
def loaded(db_conn, tmp_path):
    settings = Settings(data_dir=tmp_path)
    replay(settings, 'fuelhh', [FIXTURES / 'fuelhh_2026-12-09.json'], conn=db_conn)
    replay(settings, 'demand', [FIXTURES / 'demand_2026-12-09.json'], conn=db_conn)
    assert dbt(
        'build', '--select', '+gold_generation_halfhourly', '+assert_expected_periods_per_day'
    )
    return settings


def test_a_revision_reaches_silver_and_gold(db_conn, loaded, tmp_path):
    before = wind_period_1(db_conn)

    payload = json.loads((FIXTURES / 'fuelhh_2026-12-09.json').read_text())
    for record in payload['data']:
        if record['fuelType'] == 'WIND' and record['settlementPeriod'] == 1:
            record['generation'] += 1000
    revised = tmp_path / 'revised.json'
    revised.write_text(json.dumps(payload))
    assert replay(loaded, 'fuelhh', [revised], conn=db_conn).rows_inserted == 1

    assert dbt('build', '--select', '+gold_generation_halfhourly')

    assert wind_period_1(db_conn) == before + 1000
    rows = db_conn.execute(
        "SELECT count(*) FROM silver.silver_generation_by_fuel "
        "WHERE settlement_date = '2026-12-09' AND settlement_period = 1 AND fuel_type = 'WIND'"
    ).fetchone()[0]
    assert rows == 1
    gold_wind = db_conn.execute(
        "SELECT wind_mw FROM gold.gold_generation_halfhourly "
        "WHERE settlement_date = '2026-12-09' AND settlement_period = 1"
    ).fetchone()[0]
    assert gold_wind == before + 1000


def load_modified_day(db_conn, settings, tmp_path, *, drop_periods=(), wind_only=(), demand=None):
    """Replay the 9 Dec fixtures with some half hours removed or changed.

    drop_periods: fuelhh periods with no records at all.
    wind_only: fuelhh periods that only keep WIND.
    demand: {period: value} for initialDemandOutturn (None = missing).
    """
    fuelhh = json.loads((FIXTURES / 'fuelhh_2026-12-09.json').read_text())
    fuelhh['data'] = [
        r for r in fuelhh['data']
        if r['settlementPeriod'] not in drop_periods
        and not (r['settlementPeriod'] in wind_only and r['fuelType'] != 'WIND')
    ]
    demand_payload = json.loads((FIXTURES / 'demand_2026-12-09.json').read_text())
    for r in demand_payload['data']:
        if r['settlementPeriod'] in (demand or {}):
            r['initialDemandOutturn'] = demand[r['settlementPeriod']]
    (tmp_path / 'fuelhh.json').write_text(json.dumps(fuelhh))
    (tmp_path / 'demand.json').write_text(json.dumps(demand_payload))
    replay(settings, 'fuelhh', [tmp_path / 'fuelhh.json'], conn=db_conn)
    replay(settings, 'demand', [tmp_path / 'demand.json'], conn=db_conn)


def failures(db_conn, test_name, columns):
    return db_conn.execute(
        f'SELECT {columns} FROM dq_failures.{test_name} ORDER BY 1, 2'
    ).fetchall()


def test_small_gaps_warn_and_mark_the_day_incomplete(db_conn, tmp_path):
    settings = Settings(data_dir=tmp_path)
    load_modified_day(
        db_conn, settings, tmp_path,
        drop_periods={20}, wind_only={21}, demand={10: 0, 11: None},
    )

    result = dbt_run('build', '--select', '+gold_daily_summary')

    assert result.success  # warnings do not fail the run
    found = statuses(result)
    assert found['assert_expected_periods_per_day'] == 'warn'
    assert found['assert_fuel_coverage_per_period'] == 'warn'
    assert found['assert_demand_present_per_period'] == 'warn'
    assert found['assert_no_large_gap_per_day'] == 'pass'
    assert failures(db_conn, 'assert_expected_periods_per_day',
                    'source, settlement_date::text, periods_present, expected_periods') == [
        ('fuelhh', '2026-12-09', 47, 48)]
    assert failures(db_conn, 'assert_fuel_coverage_per_period',
                    'settlement_date::text, settlement_period, fuel_types_reported, '
                    'fuel_types_expected') == [('2026-12-09', 21, 1, 20)]
    assert failures(db_conn, 'assert_demand_present_per_period',
                    'settlement_date::text, settlement_period, demand_mw') == [
        ('2026-12-09', 10, 0), ('2026-12-09', 11, None)]
    complete = db_conn.execute(
        "SELECT is_complete FROM gold.gold_daily_summary WHERE settlement_date = '2026-12-09'"
    ).fetchall()
    assert complete == [(False,)]


def test_a_big_gap_fails_the_run(db_conn, tmp_path):
    settings = Settings(data_dir=tmp_path)
    load_modified_day(db_conn, settings, tmp_path, drop_periods={20, 21, 22, 23, 24})

    result = dbt_run('build', '--select', '+gold_daily_summary')

    assert not result.success
    assert statuses(result)['assert_no_large_gap_per_day'] == 'fail'
    assert failures(db_conn, 'assert_no_large_gap_per_day',
                    'source, settlement_date::text, periods_present, expected_periods') == [
        ('fuelhh', '2026-12-09', 43, 48)]


def test_an_old_big_gap_only_warns(db_conn, tmp_path):
    settings = Settings(data_dir=tmp_path)
    load_modified_day(db_conn, settings, tmp_path, drop_periods={20, 21, 22, 23, 24})

    # No period_check_start: the default windows apply. The big-gap check only
    # looks at the last 2 finished UK days, and 9 Dec is older than that.
    result = dbt_run('build', '--select', '+gold_daily_summary',
                     vars='{missing_day_check_days: 0}')

    assert result.success
    found = statuses(result)
    assert found['assert_no_large_gap_per_day'] == 'pass'
    assert found['gold_daily_summary'] == 'success'


def _z(moment):
    return to_utc_z(moment)


def summer_payloads(first: date, days: int):
    """API-shaped data for `days` UK days from `first`: carbon region 18,
    WIND in every half hour, and an hourly wind forecast made 3 h ahead.
    Built here so the test does not depend on any file."""
    carbon, fuelhh, windfor = [], [], []
    for offset in range(days):
        day = first + timedelta(days=offset)
        for period in range(1, periods_in_day(day) + 1):
            start = period_start_utc(day, period)
            end = start + timedelta(minutes=30)
            carbon.append({
                'from': start.strftime('%Y-%m-%dT%H:%MZ'),
                'to': end.strftime('%Y-%m-%dT%H:%MZ'),
                'regions': [{
                    'regionid': 18, 'dnoregion': 'GB', 'shortname': 'GB',
                    'intensity': {'forecast': 100, 'index': 'low'}, 'generationmix': [],
                }],
            })
            fuelhh.append({
                'dataset': 'FUELHH', 'publishTime': _z(end), 'startTime': _z(start),
                'settlementDate': day.isoformat(), 'settlementPeriod': period,
                'fuelType': 'WIND', 'generation': 1000,
            })
        midnight = london_midnight_utc(day)
        for hour in range(periods_in_day(day) // 2):
            start = midnight + timedelta(hours=hour)
            windfor.append({
                'dataset': 'WINDFOR', 'publishTime': _z(start - timedelta(hours=3)),
                'startTime': _z(start), 'generation': 1100,
            })
    return {'data': carbon}, {'data': fuelhh}, {'data': windfor}


def test_gold_lookback_keeps_whole_uk_days_in_summer(db_conn, monkeypatch):
    # In summer UK midnight is 23:00 UTC the evening before. With a UTC
    # session, comparing a timestamp with a date cut the first hour off the
    # oldest day of the look-back. The local test server is set to
    # Europe/London, which hides that, so force UTC like CI and Azure.
    monkeypatch.setenv('PGTZ', 'UTC')
    carbon, fuelhh, windfor = summer_payloads(date(2026, 7, 1), 10)
    run_id = start_run(db_conn, 'manual')
    for name, payload in (('carbon_regional', carbon), ('fuelhh', fuelhh), ('windfor', windfor)):
        source = SOURCES[name]
        load_batch(db_conn, source, run_id, None, f'{name}-test', 'sha', 200, source.parse(payload))

    select = ['+gold_daily_summary', '+gold_carbon_regional_daily', '+gold_wind_forecast_error']
    assert dbt('build', '--select', *select)   # full build
    assert dbt('build', '--select', *select)   # incremental build

    carbon_days = db_conn.execute(
        'SELECT forecast_date::text, half_hours FROM gold.gold_carbon_regional_daily '
        'WHERE region_id = 18 ORDER BY 1'
    ).fetchall()
    wind_days = db_conn.execute(
        "SELECT forecast_for_date::text, forecasts FROM gold.gold_wind_forecast_error "
        "WHERE horizon_bucket = '0-6h' ORDER BY 1"
    ).fetchall()
    assert carbon_days == [(f'2026-07-{d:02d}', 48) for d in range(1, 11)]
    assert wind_days == [(f'2026-07-{d:02d}', 24) for d in range(1, 11)]
