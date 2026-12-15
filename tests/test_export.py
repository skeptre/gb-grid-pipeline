"""The dashboard export: files, columns, the 90-day window, licence text and the leak rules.

One database with 100 synthetic days (some days missing or incomplete) is built once
for this file; every test here only reads it. Tests that need an empty or broken
database are in test_export_failures.py.
"""
import json
import re
from datetime import UTC, date, datetime, timedelta

import pytest

from gridpipe import export
from gridpipe.db import apply_migrations
from gridpipe.timeutil import london_midnight_utc
from tests.conftest import PIPELINE_SCHEMAS, _test_connection
from tests.helpers import build_days

pytest.importorskip('dbt.cli.main')

FIRST = date(2026, 8, 1)
DAYS = 100  # 1 Aug .. 8 Nov
TODAY = date(2026, 11, 8)
NOW = datetime(2026, 11, 8, 12, 30, tzinfo=UTC)
GAPS = {
    date(2026, 9, 10): None,                    # no data at all
    date(2026, 9, 20): {20, 21},                # 46 of 48 periods
    date(2026, 11, 8): set(range(21, 49)),      # today: only the first 20 periods so far
}

COLUMNS = {
    'daily_summary.json': [
        'settlement_date', 'periods_present', 'periods_expected', 'is_complete',
        'generated_mwh', 'wind_share_pct', 'renewable_share_pct', 'peak_demand_mw',
        'min_demand_mw', 'avg_gb_carbon_gco2_kwh', 'seconds_outside_operational_limits'],
    'wind_forecast_error_daily.json': [
        'forecast_for_date', 'horizon_bucket', 'forecasts', 'mae_mw', 'bias_mw'],
    'carbon_regional_daily.json': [
        'forecast_date', 'region_id', 'avg_gco2_kwh', 'min_gco2_kwh', 'max_gco2_kwh',
        'half_hours'],
    'halfhourly_90d.json': [
        'settlement_date', 'settlement_period', 'start_time', 'demand_mw',
        'total_generation_mw', 'wind_mw', 'gas_mw', 'nuclear_mw', 'renewable_mw',
        'net_imports_mw', 'pumped_storage_mw', 'wind_share_pct', 'renewable_share_pct',
        'gb_carbon_gco2_kwh'],
    'frequency_halfhourly_90d.json': [
        'period_start', 'min_hz', 'max_hz', 'avg_hz', 'readings',
        'seconds_outside_operational_limits'],
}


@pytest.fixture(scope='module')
def big():
    conn = _test_connection()
    conn.execute(f'DROP SCHEMA IF EXISTS {", ".join(PIPELINE_SCHEMAS)} CASCADE')
    apply_migrations(conn)
    build_days(conn, FIRST, DAYS, forecast_days=4, gaps=GAPS)
    yield conn
    conn.close()


@pytest.fixture(scope='module')
def files(big):
    return export.build_export(big, NOW)


def test_the_files_and_their_columns(files):
    assert set(files) == {'meta.json', *COLUMNS}
    for name, columns in COLUMNS.items():
        assert files[name]['columns'] == columns, name
        assert all(len(row) == len(columns) for row in files[name]['rows']), name


def test_rows_are_sorted_and_the_same_every_time(big, files):
    again = export.build_export(big, NOW)
    assert export.serialise(again) == export.serialise(files)
    keys = {
        'daily_summary.json': (0,), 'wind_forecast_error_daily.json': (0, 1),
        'carbon_regional_daily.json': (0, 1), 'halfhourly_90d.json': (0, 1),
        'frequency_halfhourly_90d.json': (0,),
    }
    for name, positions in keys.items():
        rows = files[name]['rows']
        sort_keys = [tuple(row[p] for p in positions) for row in rows]
        assert sort_keys == sorted(sort_keys), name
        assert len(set(sort_keys)) == len(sort_keys), f'{name}: a key twice'


def test_day_minus_89_is_in_and_day_minus_90_is_out(files):
    first_day = TODAY - timedelta(days=89)  # 11 Aug
    half_hourly = files['halfhourly_90d.json']['rows']
    days = {row[0] for row in half_hourly}
    assert min(days) == first_day.isoformat()
    assert (first_day - timedelta(days=1)).isoformat() not in days
    assert sum(1 for row in half_hourly if row[0] == first_day.isoformat()) == 48
    # Summer: UK midnight is 23:00 UTC the evening before.
    assert files['frequency_halfhourly_90d.json']['rows'][0][0] == '2026-08-10T23:00:00Z'
    # The daily file keeps every day (the first 10 days are older than 90 days).
    assert files['daily_summary.json']['rows'][0][0] == '2026-08-01'


def test_window_bounds_use_the_uk_date_of_each_bound():
    # 00:30 UK on 12 Aug (BST) is 23:30 UTC on 11 Aug: the UK date is 12 Aug.
    uk_today, first_day, start = export.window_bounds(datetime(2026, 8, 11, 23, 30, tzinfo=UTC))
    assert (uk_today, first_day) == (date(2026, 8, 12), date(2026, 5, 15))
    assert start == datetime(2026, 5, 14, 23, 0, tzinfo=UTC)
    # Clock change inside the window: 25 Oct 2026 (clocks go back) is day -89 on 22 Jan 2027.
    uk_today, first_day, start = export.window_bounds(datetime(2027, 1, 22, 12, 0, tzinfo=UTC))
    assert (uk_today, first_day) == (date(2027, 1, 22), date(2026, 10, 25))
    assert start == datetime(2026, 10, 24, 23, 0, tzinfo=UTC)
    # "today's UK midnight minus 89 days" would be an hour too late: the F26 mistake.
    naive = london_midnight_utc(uk_today) - timedelta(days=89)
    assert naive == datetime(2026, 10, 25, 0, 0, tzinfo=UTC) != start


def test_the_window_over_a_clock_change_keeps_all_50_periods(big):
    # now = 22 Jan 2027: day -89 is 25 Oct 2026, the 50-period day. UK midnight that day is
    # 2026-10-24T23:00Z (BST), so the first period starts then and none is lost.
    files = export.build_export(big, datetime(2027, 1, 22, 12, 0, tzinfo=UTC))
    half_hourly = files['halfhourly_90d.json']['rows']
    first_day = [row for row in half_hourly if row[0] == '2026-10-25']
    assert [row[1] for row in first_day] == list(range(1, 51))
    assert half_hourly[0][2] == '2026-10-24T23:00:00Z'
    assert not [row for row in half_hourly if row[0] < '2026-10-25']
    frequency = files['frequency_halfhourly_90d.json']['rows']
    assert frequency[0][0] == '2026-10-24T23:00:00Z'
    assert sum(1 for row in frequency if row[0] < '2026-10-26T00:00:00Z') == 50
    assert files['meta.json']['window']['from'] == '2026-10-25'


def test_meta_days_missing_incomplete_and_today(files):
    days = files['meta.json']['days']
    assert days['first'] == '2026-08-01'
    assert days['last_finished'] == '2026-11-07'
    assert days['today'] == {'date': '2026-11-08', 'periods_present': 20, 'periods_expected': 48}
    assert days['missing'] == ['2026-09-10']
    assert days['incomplete'] == [
        {'date': '2026-09-20', 'periods_present': 46, 'periods_expected': 48}]
    assert files['meta.json']['window'] == {
        'halfhourly_days': 90, 'from': '2026-08-11', 'to': '2026-11-08'}


def test_meta_files_match_the_files(files):
    meta = files['meta.json']
    assert meta['schema_version'] == 1
    assert meta['generated_at'] == '2026-11-08T12:30:00Z'
    assert meta['export_error'] is None
    listed = {entry['name']: entry for entry in meta['files']}
    assert set(listed) == set(COLUMNS)
    for name in COLUMNS:
        assert listed[name]['rows'] == len(files[name]['rows']) > 0
        assert listed[name]['missing'] is False
        assert listed[name]['changes'] == files[name]['changes']
        assert listed[name]['sources'] and listed[name]['covers']['from'] <= (
            listed[name]['covers']['to'])
    assert listed['carbon_regional_daily.json']['covers']['to'] == '2026-11-12'  # forecast days
    # No pipeline or dbt copy: the page reads status.json for that.
    assert 'pipeline' not in meta and 'dbt' not in meta


def test_regions_come_from_the_data(files):
    regions = files['meta.json']['regions']
    assert [r['id'] for r in regions] == list(range(1, 19))
    assert regions[0] == {'id': 1, 'name': 'North Scotland', 'is_aggregate': False}
    assert regions[17] == {'id': 18, 'name': 'GB', 'is_aggregate': True}
    carbon = files['carbon_regional_daily.json']['rows']
    assert {row[1] for row in carbon} == set(range(1, 19))


def test_every_file_carries_its_licence_text(files):
    for name in (*COLUMNS, 'meta.json'):
        data = files[name]
        texts = ' '.join(item['text'] for item in data['attribution'])
        assert 'not endorsed by Elexon or NESO' in texts, name
        assert data['changes'], name
        assert data['generated_at'] == '2026-11-08T12:30:00Z'
        bmrs = 'Contains BMRS data © Elexon Limited copyright and database right 2026.'
        assert (bmrs in texts) == (name != 'carbon_regional_daily.json'), name
        for item in data['attribution']:
            assert set(item) >= {'text', 'licence', 'url'}, name
    for name in ('daily_summary.json', 'halfhourly_90d.json', 'carbon_regional_daily.json'):
        texts = ' '.join(item['text'] for item in files[name]['attribution'])
        assert 'Changes were made' in texts, name
        assert 'CC BY 4.0' in json.dumps(files[name]['attribution'])
    for name in ('wind_forecast_error_daily.json', 'frequency_halfhourly_90d.json'):
        assert 'Carbon intensity' not in json.dumps(files[name]['attribution']), name
    # Nothing says or suggests an official status.
    everything = json.dumps(files).lower()
    assert 'official' not in everything.replace('not endorsed', '')
    assert 'endorsed by elexon or neso' in everything


def test_the_export_sql_never_touches_bronze_ops_or_the_clock():
    assert export.QUERIES
    for name, query in export.QUERIES.items():
        lowered = query.lower()
        for forbidden in ('bronze', 'quarantine', 'ops.', 'now()', 'current_date',
                          'current_timestamp', 'localtimestamp', 'statement_timestamp'):
            assert forbidden not in lowered, f'{name}: {forbidden}'
    tables = {t for q in export.QUERIES.values() for t in re.findall(
        r'(?:FROM|JOIN)\s+([a-z_]+\.[a-z_]+)', q)}
    assert tables <= {
        'gold.gold_daily_summary', 'gold.gold_wind_forecast_error',
        'gold.gold_carbon_regional_daily', 'gold.gold_generation_halfhourly',
        'gold.gold_frequency_halfhourly', 'silver.silver_carbon_regional'}


def test_no_connection_setting_reaches_a_file(big, monkeypatch):
    marker_host = 'db-marker-7f3a.postgres.database.azure.com'
    monkeypatch.setenv('PGHOST', marker_host)
    monkeypatch.setenv('PGUSER', 'marker_user_91')
    monkeypatch.setenv('PGPASSWORD', 'marker-password-55')
    text = export.serialise(export.build_export(big, NOW))
    for marker in ('db-marker-7f3a', 'marker_user_91', 'marker-password-55', 'azure.com'):
        assert marker not in ''.join(text.values())


def test_the_files_are_valid_json_without_nan(files):
    for name, text in export.serialise(files).items():
        assert 'NaN' not in text and 'Infinity' not in text, name
        assert json.loads(text)  # strict enough: our own writer used allow_nan=False


def test_the_numbers_make_sense(files):
    daily = {row[0]: row for row in files['daily_summary.json']['rows']}
    assert daily['2026-10-25'][1:3] == [50, 50]  # 50 half hours on the clock-change day
    assert daily['2026-08-01'][3] is True
    assert daily['2026-09-20'][3] is False
    for row in files['daily_summary.json']['rows']:
        assert 0 <= row[5] <= 100 and 0 <= row[6] <= 100
    for row in files['frequency_halfhourly_90d.json']['rows']:
        assert 49 < row[1] <= row[3] <= row[2] < 51
