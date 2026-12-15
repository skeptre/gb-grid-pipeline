"""dbt on top of bronze: revisions reach silver and gold, and the
period-count test catches a missing half hour.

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


def dbt(*args: str) -> bool:
    result = dbt_main.dbtRunner().invoke(
        [*args, '--project-dir', str(PROJECT), '--profiles-dir', str(PROJECT), '--vars', VARS,
         '--quiet']
    )
    return result.success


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


def test_a_missing_half_hour_fails_the_period_check(db_conn, loaded):
    db_conn.execute(
        "DELETE FROM silver.silver_generation_by_fuel "
        "WHERE settlement_date = '2026-12-09' AND settlement_period = 20"
    )
    assert not dbt('test', '--select', 'assert_expected_periods_per_day')
    failure = db_conn.execute(
        'SELECT source, settlement_date::text, periods_present, expected_periods '
        'FROM dq_failures.assert_expected_periods_per_day'
    ).fetchall()
    assert failure == [('fuelhh', '2026-12-09', 47, 48)]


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
