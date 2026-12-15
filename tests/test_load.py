from datetime import UTC, datetime, timedelta

from gridpipe.ingest import start_run
from gridpipe.load import load_batch
from gridpipe.sources import SOURCES
from tests.conftest import fixture_json

FUELHH = SOURCES['fuelhh']
CARBON = SOURCES['carbon_regional']

T1 = datetime(2026, 12, 9, 1, 0, tzinfo=UTC)
T2 = T1 + timedelta(hours=1)
T3 = T1 + timedelta(hours=2)
T4 = T1 + timedelta(hours=3)


def count(conn, sql, *params):
    return conn.execute(sql, params).fetchone()[0]


def test_loading_the_same_data_twice_adds_nothing(db_conn):
    run_id = start_run(db_conn, 'manual')
    parsed = FUELHH.parse(fixture_json('fuelhh_2026-12-09.json'))
    first = load_batch(db_conn, FUELHH, run_id, None, 'k1', 'sha', 200, parsed, fetched_at=T1)
    second = load_batch(db_conn, FUELHH, run_id, None, 'k2', 'sha', 200, parsed, fetched_at=T2)
    assert (first.fetched, first.inserted) == (960, 960)
    assert (second.fetched, second.inserted) == (960, 0)
    assert count(db_conn, 'SELECT count(*) FROM bronze.elexon_fuelhh') == 960
    assert count(db_conn, 'SELECT count(*) FROM ops.ingest_batches') == 2


def test_a_revised_figure_is_stored_as_a_new_version(db_conn):
    run_id = start_run(db_conn, 'manual')
    payload = fixture_json('fuelhh_2026-12-09.json')
    parsed = FUELHH.parse(payload)
    load_batch(db_conn, FUELHH, run_id, None, 'k1', 'sha', 200, parsed, fetched_at=T1)

    record = payload['data'][0]
    record['generation'] += 1
    parsed = FUELHH.parse(payload)
    result = load_batch(db_conn, FUELHH, run_id, None, 'k2', 'sha', 200, parsed, fetched_at=T2)

    assert result.inserted == 1
    versions = count(
        db_conn,
        'SELECT count(*) FROM bronze.elexon_fuelhh '
        'WHERE settlement_date = %s AND settlement_period = %s AND fuel_type = %s',
        record['settlementDate'], record['settlementPeriod'], record['fuelType'],
    )
    assert versions == 2


def test_rejects_go_to_quarantine_with_reasons(db_conn):
    run_id = start_run(db_conn, 'manual')
    payload = fixture_json('fuelhh_2026-12-09.json')
    payload['data'][0]['generation'] = 'abc'
    payload['data'][1]['settlementPeriod'] = 49
    result = load_batch(
        db_conn, FUELHH, run_id, None, 'k', 'sha', 200, FUELHH.parse(payload), fetched_at=T1
    )
    assert (result.inserted, result.quarantined) == (958, 2)
    reasons = sorted(r[0] for r in db_conn.execute('SELECT reason FROM ops.quarantine'))
    assert reasons == ['bad_type:generation', 'period_out_of_range']
    stored = db_conn.execute(
        "SELECT record->>'generation' FROM ops.quarantine WHERE reason = 'bad_type:generation'"
    ).fetchone()[0]
    assert stored == 'abc'


def test_json_column_loads(db_conn):
    run_id = start_run(db_conn, 'manual')
    parsed = CARBON.parse(fixture_json('carbon_regional_2026-12-09T00_02.json'))
    result = load_batch(db_conn, CARBON, run_id, None, 'k', 'sha', 200, parsed, fetched_at=T1)
    assert result.inserted == 90
    fuels = count(
        db_conn,
        'SELECT jsonb_array_length(generation_mix) FROM bronze.carbon_regional '
        'WHERE region_id = 18 LIMIT 1',
    )
    assert fuels >= 9


# ------------------------------------------------- versions ordered by fetch time


def _one_wind_record(generation: int) -> dict:
    payload = fixture_json('fuelhh_2026-12-09.json')
    record = next(r for r in payload['data'] if r['fuelType'] == 'WIND')
    record = dict(record, generation=generation)
    return {'data': [record]}


def _load_wind(conn, generation: int, fetched_at: datetime) -> int:
    run_id = start_run(conn, 'manual')
    parsed = FUELHH.parse(_one_wind_record(generation))
    return load_batch(
        conn, FUELHH, run_id, None, 'k', 'sha', 200, parsed, fetched_at=fetched_at
    ).inserted


def _wind_versions(conn) -> list[int]:
    """Generation of every stored version of the test record, oldest id first."""
    return [
        row[0]
        for row in conn.execute(
            'SELECT generation_mw FROM bronze.elexon_fuelhh ORDER BY id'
        ).fetchall()
    ]


def _newest_wind(conn) -> int:
    return conn.execute(
        'SELECT generation_mw FROM bronze.elexon_fuelhh '
        'ORDER BY fetched_at DESC, id DESC LIMIT 1'
    ).fetchone()[0]


def test_a_value_that_comes_back_is_stored_again(db_conn):
    # A, then B, then A again: three versions, and A is the newest.
    assert _load_wind(db_conn, 100, T1) == 1
    assert _load_wind(db_conn, 200, T2) == 1
    assert _load_wind(db_conn, 100, T3) == 1
    assert _wind_versions(db_conn) == [100, 200, 100]
    assert _newest_wind(db_conn) == 100


def test_a_response_from_the_past_is_placed_at_its_own_time(db_conn):
    assert _load_wind(db_conn, 100, T1) == 1
    assert _load_wind(db_conn, 200, T3) == 1
    # C was fetched between A and B. It differs from A, so it is stored,
    # but B stays the newest version.
    assert _load_wind(db_conn, 300, T2) == 1
    assert _newest_wind(db_conn) == 200
    # Loading the same response again adds nothing.
    assert _load_wind(db_conn, 300, T2) == 0
    assert _wind_versions(db_conn) == [100, 200, 300]


def test_float_noise_in_carbon_percentages_makes_no_version(db_conn):
    run_id = start_run(db_conn, 'manual')
    payload = fixture_json('carbon_regional_2026-12-09T00_02.json')
    first = load_batch(
        db_conn, CARBON, run_id, None, 'k1', 'sha', 200, CARBON.parse(payload), fetched_at=T1
    )
    # The same percentages as 8.0 instead of 8: a different hash, the same value.
    for period in payload['data']:
        for region in period['regions']:
            for mix in region['generationmix']:
                mix['perc'] = float(mix['perc'])
    floats = CARBON.parse(payload)
    original = CARBON.parse(fixture_json('carbon_regional_2026-12-09T00_02.json'))
    assert [r['record_hash'] for r in floats.rows] != [r['record_hash'] for r in original.rows]
    second = load_batch(db_conn, CARBON, run_id, None, 'k2', 'sha', 200, floats, fetched_at=T2)
    assert (first.inserted, second.inserted) == (90, 0)


def test_known_limit_a_replayed_file_can_win_until_the_next_fetch(db_conn):
    # Documented limit (ADR 0007): the B fetch failed, its raw file was kept,
    # A came back and was not stored (it equals A). Replaying B later makes B
    # the newest version, although A is what the API says now.
    assert _load_wind(db_conn, 100, T1) == 1
    assert _load_wind(db_conn, 100, T3) == 0
    assert _load_wind(db_conn, 200, T2) == 1
    assert _newest_wind(db_conn) == 200
    # The next real fetch sees A and stores it, so A is the newest again.
    assert _load_wind(db_conn, 100, T4) == 1
    assert _newest_wind(db_conn) == 100
