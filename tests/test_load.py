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


# ------------------------------------------------ one key twice in one response


def _silver(conn, model, select):
    from tests.test_dbt import dbt_run  # imported here: the dbt tests need dbt installed

    assert dbt_run('run', '--select', model).success
    return conn.execute(select).fetchall()


def test_duplicate_fuelhh_key_in_a_response_is_quarantined_and_silver_keeps_the_earlier_value(
    db_conn,
):
    base = fixture_json('fuelhh_2026-12-09.json')
    wind = next(r for r in base['data'] if r['fuelType'] == 'WIND' and r['settlementPeriod'] == 1)
    run_id = start_run(db_conn, 'manual')
    first = FUELHH.parse({'data': [dict(wind, generation=100)]})
    load_batch(db_conn, FUELHH, run_id, None, 'k1', 'sha', 200, first, fetched_at=T1)

    twice = {'data': [
        dict(wind, generation=200),
        dict(wind, generation=300),  # same key, other value: both are set aside
        dict(wind, settlementPeriod=2, startTime='2026-12-09T00:30:00Z', generation=7),
        dict(wind, settlementPeriod=2, startTime='2026-12-09T00:30:00Z', generation=7),  # identical
    ]}
    result = load_batch(
        db_conn, FUELHH, run_id, None, 'k2', 'sha', 200, FUELHH.parse(twice), fetched_at=T2
    )

    assert (result.fetched, result.inserted, result.quarantined) == (4, 1, 2)
    reasons = db_conn.execute('SELECT reason FROM ops.quarantine').fetchall()
    assert reasons == [('duplicate_key',), ('duplicate_key',)]
    rows = _silver(
        db_conn, 'silver_generation_by_fuel',
        'SELECT settlement_period, generation_mw FROM silver.silver_generation_by_fuel '
        "WHERE fuel_type = 'WIND' ORDER BY 1",
    )
    assert rows == [(1, 100), (2, 7)]  # period 1 keeps the earlier version


def test_duplicate_carbon_key_in_a_response_is_quarantined_and_silver_keeps_the_earlier_value(
    db_conn,
):
    payload = fixture_json('carbon_regional_2026-12-09T00_02.json')
    region = next(r for r in payload['data'][0]['regions'] if r['regionid'] == 18)
    period = dict(payload['data'][0], regions=[region])
    run_id = start_run(db_conn, 'manual')
    first = CARBON.parse({'data': [period]})
    assert load_batch(db_conn, CARBON, run_id, None, 'k1', 'sha', 200, first,
                      fetched_at=T1).inserted == 1

    forecast = region['intensity']['forecast']
    other = dict(region, intensity=dict(region['intensity'], forecast=forecast + 50))
    twice = {'data': [dict(period, regions=[other, region])]}
    # `region` equals the stored value, but it differs from `other`: both go.
    result = load_batch(
        db_conn, CARBON, run_id, None, 'k2', 'sha', 200, CARBON.parse(twice), fetched_at=T2
    )

    assert (result.fetched, result.inserted, result.quarantined) == (2, 0, 2)
    reasons = db_conn.execute('SELECT reason FROM ops.quarantine').fetchall()
    assert reasons == [('duplicate_key',), ('duplicate_key',)]
    rows = _silver(
        db_conn, 'silver_carbon_regional',
        'SELECT forecast_gco2_kwh FROM silver.silver_carbon_regional WHERE region_id = 18',
    )
    assert rows == [(region['intensity']['forecast'],)]


def _payload_with_one_bad_record():
    payload = fixture_json('fuelhh_2026-12-09.json')
    payload['data'][0]['generation'] = 'abc'
    return payload


def test_a_record_quarantined_again_is_counted_not_copied(db_conn):
    payload = _payload_with_one_bad_record()
    batches = []
    for hour, key in ((T1, 'k1'), (T2, 'k2'), (T3, 'k3')):
        run_id = start_run(db_conn, 'manual')
        result = load_batch(
            db_conn, FUELHH, run_id, None, key, 'sha', 200, FUELHH.parse(payload),
            fetched_at=hour,
        )
        assert result.quarantined == 1  # still counted for each batch
        batches.append(result.batch_id)

    rows = db_conn.execute(
        'SELECT batch_id, seen_count, quarantined_at < last_seen_at FROM ops.quarantine'
    ).fetchall()
    assert rows == [(batches[0], 3, True)]
    assert count(
        db_conn, 'SELECT rows_quarantined FROM ops.ingest_batches WHERE batch_id = %s', batches[2]
    ) == 1


def test_the_same_bad_record_twice_in_one_response_counts_twice(db_conn):
    payload = _payload_with_one_bad_record()
    payload['data'].append(dict(payload['data'][0]))
    run_id = start_run(db_conn, 'manual')
    result = load_batch(
        db_conn, FUELHH, run_id, None, 'k', 'sha', 200, FUELHH.parse(payload), fetched_at=T1
    )
    assert result.quarantined >= 2
    assert db_conn.execute(
        'SELECT count(*), sum(seen_count) FROM ops.quarantine'
    ).fetchone() == (1, result.quarantined)
