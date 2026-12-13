from gridpipe.ingest import start_run
from gridpipe.load import load_batch
from gridpipe.sources import SOURCES
from tests.conftest import fixture_json

FUELHH = SOURCES['fuelhh']
CARBON = SOURCES['carbon_regional']


def count(conn, sql, *params):
    return conn.execute(sql, params).fetchone()[0]


def test_loading_the_same_data_twice_adds_nothing(db_conn):
    run_id = start_run(db_conn, 'manual')
    parsed = FUELHH.parse(fixture_json('fuelhh_2026-12-09.json'))
    first = load_batch(db_conn, FUELHH, run_id, None, 'k1', 'sha', 200, parsed)
    second = load_batch(db_conn, FUELHH, run_id, None, 'k2', 'sha', 200, parsed)
    assert (first.fetched, first.inserted) == (960, 960)
    assert (second.fetched, second.inserted) == (960, 0)
    assert count(db_conn, 'SELECT count(*) FROM bronze.elexon_fuelhh') == 960
    assert count(db_conn, 'SELECT count(*) FROM ops.ingest_batches') == 2


def test_a_revised_figure_is_stored_as_a_new_version(db_conn):
    run_id = start_run(db_conn, 'manual')
    payload = fixture_json('fuelhh_2026-12-09.json')
    load_batch(db_conn, FUELHH, run_id, None, 'k1', 'sha', 200, FUELHH.parse(payload))

    record = payload['data'][0]
    record['generation'] += 1
    result = load_batch(db_conn, FUELHH, run_id, None, 'k2', 'sha', 200, FUELHH.parse(payload))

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
    result = load_batch(db_conn, FUELHH, run_id, None, 'k', 'sha', 200, FUELHH.parse(payload))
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
    result = load_batch(db_conn, CARBON, run_id, None, 'k', 'sha', 200, parsed)
    assert result.inserted == 90
    fuels = count(
        db_conn,
        'SELECT jsonb_array_length(generation_mix) FROM bronze.carbon_regional '
        'WHERE region_id = 18 LIMIT 1',
    )
    assert fuels >= 9
