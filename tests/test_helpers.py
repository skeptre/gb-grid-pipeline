"""The shared test data builder: 100 synthetic UK days reach the gold tables."""
from datetime import date

import pytest

from tests.helpers import build_days

pytest.importorskip('dbt.cli.main')


def test_100_days_give_100_daily_summary_rows(db_conn):
    first = date(2026, 8, 1)
    build_days(db_conn, first, 100)

    days = db_conn.execute(
        'SELECT count(*), min(settlement_date), max(settlement_date), '
        'count(*) FILTER (WHERE is_complete) FROM gold.gold_daily_summary'
    ).fetchone()
    assert days == (100, first, date(2026, 11, 8), 100)
    # The 25 Oct clock change (50 periods) is inside the range.
    assert db_conn.execute(
        "SELECT periods_present FROM gold.gold_daily_summary WHERE settlement_date = '2026-10-25'"
    ).fetchone() == (50,)
    for table, minimum in (
        ('gold_frequency_halfhourly', 4800), ('gold_wind_forecast_error', 100 * 4),
    ):
        assert db_conn.execute(f'SELECT count(*) FROM gold.{table}').fetchone()[0] >= minimum
    assert db_conn.execute(
        'SELECT count(DISTINCT region_id) FROM gold.gold_carbon_regional_daily'
    ).fetchone() == (18,)
