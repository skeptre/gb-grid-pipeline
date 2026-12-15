"""dbt on top of bronze: revisions reach silver and gold, a small gap warns
and a big one fails the run, and gold keeps whole UK days in summer.

Runs dbt in-process against the test database. Slower than the other tests
(a few seconds per dbt call).
"""
import json
from datetime import UTC, date, datetime, timedelta
from pathlib import Path

import pytest

from gridpipe.config import Settings
from gridpipe.ingest import replay, start_run
from gridpipe.load import load_batch
from gridpipe.sources import SOURCES
from gridpipe.timeutil import london_midnight_utc, period_start_utc, periods_in_day, to_utc_z
from tests.conftest import FIXTURES

# Fetch times for the data these tests load, one hour apart.
T1 = datetime(2026, 12, 10, 1, 0, tzinfo=UTC)
T2 = datetime(2026, 12, 10, 2, 0, tzinfo=UTC)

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
    fuelhh, demand = FIXTURES / 'fuelhh_2026-12-09.json', FIXTURES / 'demand_2026-12-09.json'
    replay(settings, 'fuelhh', [fuelhh], conn=db_conn, fetched_at=T1)
    replay(settings, 'demand', [demand], conn=db_conn, fetched_at=T1)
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
    assert replay(loaded, 'fuelhh', [revised], conn=db_conn, fetched_at=T2).rows_inserted == 1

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
    replay(settings, 'fuelhh', [tmp_path / 'fuelhh.json'], conn=db_conn, fetched_at=T1)
    replay(settings, 'demand', [tmp_path / 'demand.json'], conn=db_conn, fetched_at=T1)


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
        parsed = source.parse(payload)
        load_batch(
            db_conn, source, run_id, None, f'{name}-test', 'sha', 200, parsed, fetched_at=T1
        )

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


# ------------------------------------------- silver keeps the version fetched last


def silver_rows(conn):
    return conn.execute(
        'SELECT * FROM silver.silver_generation_by_fuel '
        'ORDER BY settlement_date, settlement_period, fuel_type'
    ).fetchall()


def wind_file(path: Path, delta: int) -> Path:
    """The 9 Dec FUELHH sample with WIND of period 1 changed by `delta`."""
    payload = json.loads((FIXTURES / 'fuelhh_2026-12-09.json').read_text())
    for record in payload['data']:
        if record['fuelType'] == 'WIND' and record['settlementPeriod'] == 1:
            record['generation'] += delta
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload))
    return path


def silver_run() -> bool:
    return dbt('run', '--select', 'silver_generation_by_fuel')


def assert_full_refresh_gives_the_same_rows(db_conn):
    before = silver_rows(db_conn)
    assert dbt('run', '--full-refresh', '--select', 'silver_generation_by_fuel')
    assert silver_rows(db_conn) == before


def test_a_value_that_comes_back_is_the_one_silver_shows(db_conn, tmp_path):
    # M1a: original, then +1000, then the original again. The last fetch wins.
    settings = Settings(data_dir=tmp_path)
    original = FIXTURES / 'fuelhh_2026-12-09.json'
    t0, t1, t2 = (datetime(2026, 12, 10, hour, 0, tzinfo=UTC) for hour in (1, 2, 3))

    replay(settings, 'fuelhh', [original], conn=db_conn, fetched_at=t0)
    assert silver_run()
    first = wind_period_1(db_conn)

    plus = wind_file(tmp_path / 'plus.json', 1000)
    assert replay(settings, 'fuelhh', [plus], conn=db_conn, fetched_at=t1).rows_inserted == 1
    assert silver_run()
    assert wind_period_1(db_conn) == first + 1000

    assert replay(settings, 'fuelhh', [original], conn=db_conn, fetched_at=t2).rows_inserted == 1
    assert silver_run()
    assert wind_period_1(db_conn) == first
    assert_full_refresh_gives_the_same_rows(db_conn)


def test_a_replay_of_an_older_file_does_not_replace_a_newer_value(db_conn, tmp_path):
    # M1b: the newest fetch (+1000) must stay, even though an older response is
    # loaded afterwards and so gets a higher id.
    settings = Settings(data_dir=tmp_path)
    t0 = datetime(2026, 12, 9, 0, 30, tzinfo=UTC)
    t2 = datetime(2026, 12, 10, 0, 30, tzinfo=UTC)
    replay(settings, 'fuelhh', [FIXTURES / 'fuelhh_2026-12-09.json'], conn=db_conn, fetched_at=t0)
    assert silver_run()
    first = wind_period_1(db_conn)

    plus = wind_file(tmp_path / 'plus.json', 1000)
    replay(settings, 'fuelhh', [plus], conn=db_conn, fetched_at=t2)
    assert silver_run()
    assert wind_period_1(db_conn) == first + 1000

    # The file name shows it was fetched at 12:00 on 9 Dec, between the two.
    old = wind_file(
        tmp_path / 'raw' / 'fuelhh' / '2026' / '12' / '09'
        / '120000_20261209T0000Z_20261210T0000Z.json',
        500,
    )
    assert replay(settings, 'fuelhh', [old], conn=db_conn).rows_inserted == 1
    assert silver_run()
    assert wind_period_1(db_conn) == first + 1000
    assert_full_refresh_gives_the_same_rows(db_conn)


# ---------------------------- an incremental silver run reads only the new keys

FREQ_ROWS = 200_000
NEW_ROWS = 10


def add_freq_rows(conn, first: int, count: int, start: str) -> None:
    """Bronze frequency rows with values of their own (15 s apart from `start`)."""
    conn.execute(
        'INSERT INTO bronze.elexon_freq '
        '(batch_id, fetched_at, record_hash, measurement_time, frequency_hz) '
        "SELECT 1, %s::timestamptz, sha256(convert_to(i::text, 'UTF8')), "
        "%s::timestamptz + i * interval '15 seconds', 49.9 + (i %% 100) / 1000.0 "
        'FROM generate_series(%s, %s) AS i',
        (start, start, first, first + count - 1),
    )


def plan_buffers(node) -> int:
    """Shared blocks (hit + read) that the plan nodes scanning elexon_freq used."""
    own = 0
    if node.get('Relation Name') == 'elexon_freq':
        own = node['Shared Hit Blocks'] + node['Shared Read Blocks']
    return own + sum(plan_buffers(child) for child in node.get('Plans', []))


def check_incremental_silver_frequency(conn, new_rows: int) -> tuple[int, int]:
    """Compile the incremental model, EXPLAIN it, and return (blocks, table pages)."""
    import re

    result = dbt_run('compile', '--select', 'silver_frequency')
    assert result.success
    compiled = result.result.results[0].node.compiled_code
    assert 'lateral' in compiled.lower()
    assert re.search(r'\bid\s*>\s*\d+', compiled), 'the high-water id must be a number'

    explain = conn.execute(
        'EXPLAIN (ANALYZE, BUFFERS, FORMAT JSON) ' + compiled.strip().rstrip(';')
    ).fetchone()[0][0]['Plan']
    assert explain['Actual Rows'] == new_rows
    pages = conn.execute(
        "SELECT relpages FROM pg_class WHERE oid = 'bronze.elexon_freq'::regclass"
    ).fetchone()[0]
    return plan_buffers(explain), pages


@pytest.fixture
def big_freq_table(db_conn):
    run_id = start_run(db_conn, 'manual')
    batch_id = db_conn.execute(
        "INSERT INTO ops.ingest_batches (run_id, source) VALUES (%s, 'freq') RETURNING batch_id",
        (run_id,),
    ).fetchone()[0]
    assert batch_id == 1
    add_freq_rows(db_conn, 1, FREQ_ROWS, '2026-12-01T00:00Z')
    db_conn.execute('ANALYZE bronze.elexon_freq')
    assert dbt('run', '--select', 'silver_frequency')
    return db_conn


def test_incremental_silver_reads_only_new_keys(big_freq_table):
    conn = big_freq_table
    # Case 1: ids follow the order of the rows on disk (a freshly loaded table).
    add_freq_rows(conn, FREQ_ROWS + 1, NEW_ROWS, '2026-12-20T00:00Z')
    conn.execute('ANALYZE bronze.elexon_freq')
    blocks, pages = check_incremental_silver_frequency(conn, NEW_ROWS)
    assert blocks < pages * 0.10, f'read {blocks} of {pages} pages'
    assert dbt('run', '--select', 'silver_frequency')
    assert conn.execute('SELECT count(*) FROM silver.silver_frequency').fetchone()[0] == (
        FREQ_ROWS + NEW_ROWS
    )


def test_incremental_silver_reads_only_new_keys_after_a_full_rewrite(big_freq_table):
    conn = big_freq_table
    # Case 2: V004 rewrites every bronze row, so ids no longer follow disk
    # order. Rewriting in three passes with a VACUUM between them reproduces
    # that: later passes fill the holes that the earlier ones left.
    for remainder in range(3):
        conn.execute(
            'UPDATE bronze.elexon_freq SET frequency_hz = frequency_hz WHERE id %% 3 = %s',
            (remainder,),
        )
        conn.execute('VACUUM bronze.elexon_freq')
    add_freq_rows(conn, FREQ_ROWS + 1, NEW_ROWS, '2026-12-20T00:00Z')
    conn.execute('ANALYZE bronze.elexon_freq')
    correlation = conn.execute(
        "SELECT correlation FROM pg_stats WHERE schemaname = 'bronze' "
        "AND tablename = 'elexon_freq' AND attname = 'id'"
    ).fetchone()[0]
    assert correlation < 0.9, 'the rewrite should have put ids out of disk order'

    blocks, pages = check_incremental_silver_frequency(conn, NEW_ROWS)
    assert blocks < pages * 0.10, f'read {blocks} of {pages} pages'
