"""dbt on top of bronze: revisions reach silver and gold, and the
period-count test catches a missing half hour.

Runs dbt in-process against the test database. Slower than the other tests
(a few seconds per dbt call).
"""
import json
from pathlib import Path

import pytest

from gridpipe.config import Settings
from gridpipe.ingest import replay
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
