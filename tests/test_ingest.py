"""The whole ingest flow against a test database, with the APIs replaced by
recorded responses (httpx.MockTransport). No network is used."""
import gzip
import json
from datetime import UTC, datetime

import httpx
import pytest

from gridpipe.config import Settings
from gridpipe.http import make_client
from gridpipe.ingest import get_watermark, replay, run
from gridpipe.storage import LocalStore, fetched_at_from_key
from tests.conftest import FIXTURES

NOW = datetime(2026, 12, 10, 1, 17, tzinfo=UTC)
T1 = datetime(2026, 12, 10, 1, 0, tzinfo=UTC)
T2 = datetime(2026, 12, 10, 2, 0, tzinfo=UTC)

RESPONSES = {
    '/bmrs/api/v1/datasets/FUELHH': 'fuelhh_2026-12-09.json',
    '/bmrs/api/v1/demand/outturn': 'demand_2026-12-09.json',
    '/bmrs/api/v1/datasets/WINDFOR': 'windfor_2026-12-12T00_12.json',
    '/bmrs/api/v1/datasets/FREQ': 'freq_2026-12-12T00_01.json',
}


def fake_api(broken: set[str] = frozenset()):
    """Serve the recorded file for each endpoint. Endpoints in `broken` return 500."""

    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        name = 'carbon_regional' if path.startswith('/regional/') else path
        if name in broken:
            return httpx.Response(500)
        if path.startswith('/regional/intensity/'):
            body = (FIXTURES / 'carbon_regional_2026-12-09T00_02.json').read_bytes()
        else:
            body = (FIXTURES / RESPONSES[path]).read_bytes()
        return httpx.Response(200, content=body, headers={'Content-Type': 'application/json'})

    return make_client(httpx.MockTransport(handler))


@pytest.fixture
def no_waiting(monkeypatch):
    monkeypatch.setattr('gridpipe.http.time.sleep', lambda _seconds: None)


def bronze_total(conn):
    tables = ['elexon_fuelhh', 'elexon_demand', 'elexon_windfor', 'elexon_freq', 'carbon_regional']
    return sum(conn.execute(f'SELECT count(*) FROM bronze.{t}').fetchone()[0] for t in tables)


def test_running_the_same_window_twice_changes_nothing(db_conn, tmp_path):
    settings = Settings(data_dir=tmp_path)
    store = LocalStore(tmp_path / 'raw')

    first = run(settings, now=NOW, client=fake_api(), store=store, conn=db_conn)
    rows_after_first = bronze_total(db_conn)
    second = run(settings, now=NOW, client=fake_api(), store=store, conn=db_conn)

    assert first.status == second.status == 'success'
    assert first.rows_inserted == rows_after_first == 960 + 48 + 365 + 241 + 90
    assert second.rows_inserted == 0
    assert bronze_total(db_conn) == rows_after_first

    # Every API call left an exact, readable copy of its response.
    batches = db_conn.execute('SELECT raw_key FROM ops.ingest_batches').fetchall()
    assert batches and all(store.exists(key) for (key,) in batches)
    sample = json.loads(gzip.decompress(store.get_bytes(batches[0][0])))
    assert 'data' in sample

    statuses = [r[0] for r in db_conn.execute('SELECT status FROM ops.pipeline_runs')]
    assert statuses == ['success', 'success']


def test_a_broken_source_fails_the_run_but_not_the_others(db_conn, tmp_path, no_waiting):
    settings = Settings(data_dir=tmp_path)
    result = run(
        settings,
        now=NOW,
        client=fake_api(broken={'carbon_regional'}),
        store=LocalStore(tmp_path / 'raw'),
        conn=db_conn,
    )
    assert result.status == 'failed'
    assert list(result.errors) == ['carbon_regional']
    assert 'HTTP 500' in result.errors['carbon_regional']

    # The healthy sources loaded and moved on; the broken one will be asked again.
    assert db_conn.execute('SELECT count(*) FROM bronze.elexon_fuelhh').fetchone()[0] == 960
    assert get_watermark(db_conn, 'fuelhh') == NOW
    assert get_watermark(db_conn, 'carbon_regional') is None

    row = db_conn.execute('SELECT status, error_message FROM ops.pipeline_runs').fetchone()
    assert row[0] == 'failed' and 'carbon_regional' in row[1]


def test_fail_on_purpose_marks_the_run_failed(db_conn, tmp_path):
    result = run(
        Settings(data_dir=tmp_path),
        now=NOW,
        sources=['freq'],
        client=fake_api(),
        store=LocalStore(tmp_path / 'raw'),
        conn=db_conn,
        fail_on_purpose=True,
    )
    assert result.status == 'failed'
    assert 'forced' in result.errors


def test_replay_of_a_revised_file_adds_one_version(db_conn, tmp_path):
    settings = Settings(data_dir=tmp_path)
    original = FIXTURES / 'fuelhh_2026-12-09.json'
    assert replay(settings, 'fuelhh', [original], conn=db_conn, fetched_at=T1).rows_inserted == 960

    payload = json.loads(original.read_text())
    payload['data'][5]['generation'] += 250
    revised = tmp_path / 'revised.json.gz'
    revised.write_bytes(gzip.compress(json.dumps(payload).encode()))

    # The original file again, at the same time: nothing new.
    again = replay(settings, 'fuelhh', [original], conn=db_conn, fetched_at=T1)
    assert again.rows_inserted == 0
    result = replay(settings, 'fuelhh', [revised], conn=db_conn, fetched_at=T2)
    assert result.status == 'success'
    assert result.rows_inserted == 1


def raw_file(folder, name, payload):
    """Write a response as a gzip file named like a raw key."""
    path = folder / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(gzip.compress(json.dumps(payload).encode()))
    return path


def runs_in_database(conn):
    return conn.execute('SELECT count(*) FROM ops.pipeline_runs').fetchone()[0]


def test_a_run_stores_the_time_its_raw_key_shows(db_conn, tmp_path):
    store = LocalStore(tmp_path / 'raw')
    run(Settings(data_dir=tmp_path), now=NOW, client=fake_api(), store=store, conn=db_conn)

    checked = 0
    for table in ('elexon_fuelhh', 'elexon_demand', 'elexon_windfor', 'elexon_freq',
                  'carbon_regional'):
        rows = db_conn.execute(
            f'SELECT DISTINCT t.fetched_at, b.raw_key FROM bronze.{table} AS t '
            'JOIN ops.ingest_batches AS b USING (batch_id)'
        ).fetchall()
        assert rows
        for fetched_at, raw_key in rows:
            assert fetched_at == fetched_at_from_key(raw_key)
            checked += 1
    assert checked >= 5


def test_replay_of_a_folder_loads_every_file_at_its_own_time(db_conn, tmp_path):
    original = json.loads((FIXTURES / 'fuelhh_2026-12-09.json').read_text())
    revised = json.loads((FIXTURES / 'fuelhh_2026-12-09.json').read_text())
    revised['data'][5]['generation'] += 250
    day = tmp_path / 'raw' / 'fuelhh' / '2026' / '12' / '09'
    raw_file(day, '010000_20261208T0000Z_20261209T0000Z.json.gz', original)
    raw_file(day, '020000_20261208T0000Z_20261209T0000Z.json.gz', revised)

    result = replay(Settings(data_dir=tmp_path), 'fuelhh', [day], conn=db_conn)

    assert (result.status, result.rows_inserted) == ('success', 961)
    times = db_conn.execute(
        'SELECT fetched_at, count(*) FROM bronze.elexon_fuelhh GROUP BY 1 ORDER BY 1'
    ).fetchall()
    assert times == [
        (datetime(2026, 12, 9, 1, 0, tzinfo=UTC), 960),
        (datetime(2026, 12, 9, 2, 0, tzinfo=UTC), 1),
    ]


def test_replay_of_an_empty_folder_is_refused(db_conn, tmp_path):
    with pytest.raises(ValueError, match='no .json'):
        replay(Settings(data_dir=tmp_path), 'fuelhh', [tmp_path], conn=db_conn)
    assert runs_in_database(db_conn) == 0


def test_replay_of_a_plain_file_needs_a_fetch_time(db_conn, tmp_path):
    plain = FIXTURES / 'fuelhh_2026-12-09.json'
    with pytest.raises(ValueError, match='--fetched-at'):
        replay(Settings(data_dir=tmp_path), 'fuelhh', [plain], conn=db_conn)
    assert runs_in_database(db_conn) == 0


def test_fetched_at_is_for_one_file_only(db_conn, tmp_path):
    first = FIXTURES / 'fuelhh_2026-12-09.json'
    second = FIXTURES / 'fuelhh_wind_2026-10-25.json'
    with pytest.raises(ValueError, match='one file'):
        replay(Settings(data_dir=tmp_path), 'fuelhh', [first, second], conn=db_conn, fetched_at=T1)
    assert runs_in_database(db_conn) == 0


def test_fetched_at_is_refused_when_the_path_shows_the_time(db_conn, tmp_path):
    shown = raw_file(
        tmp_path / 'fuelhh' / '2026' / '12' / '09',
        '010203_20261208T0100Z_20261209T0117Z.json.gz',
        json.loads((FIXTURES / 'fuelhh_2026-12-09.json').read_text()),
    )
    with pytest.raises(ValueError, match='already shows'):
        replay(Settings(data_dir=tmp_path), 'fuelhh', [shown], conn=db_conn, fetched_at=T1)
    assert runs_in_database(db_conn) == 0


def test_the_replay_command_refuses_a_plain_file_and_writes_no_run(db_conn, capsys):
    from gridpipe.cli import main

    code = main(['replay', '--source', 'fuelhh', str(FIXTURES / 'fuelhh_2026-12-09.json')])

    assert code != 0
    assert '--fetched-at' in capsys.readouterr().err
    assert runs_in_database(db_conn) == 0
def test_backfill_loads_whole_days_and_leaves_watermarks_alone(db_conn, tmp_path):
    from datetime import date

    from gridpipe.ingest import backfill

    requested = []

    def handler(request: httpx.Request) -> httpx.Response:
        requested.append(request.url)
        return httpx.Response(200, content=(FIXTURES / RESPONSES[request.url.path]).read_bytes())

    result = backfill(
        Settings(data_dir=tmp_path),
        date(2026, 12, 9),
        date(2026, 12, 9),
        sources=['fuelhh', 'freq'],
        client=make_client(httpx.MockTransport(handler)),
        store=LocalStore(tmp_path / 'raw'),
        conn=db_conn,
    )
    assert result.status == 'success'
    assert result.rows_inserted == 960 + 241
    assert get_watermark(db_conn, 'fuelhh') is None
    trigger = db_conn.execute('SELECT trigger FROM ops.pipeline_runs').fetchone()[0]
    assert trigger == 'backfill'

    fuelhh_call = next(url for url in requested if url.path.endswith('/FUELHH'))
    assert fuelhh_call.params['settlementDateFrom'] == '2026-12-09'
    # A whole UK day ends at the next local midnight, so the 10th is asked for too.
    assert fuelhh_call.params['settlementDateTo'] == '2026-12-10'
    freq_call = next(url for url in requested if url.path.endswith('/FREQ'))
    assert freq_call.params['measurementDateTimeFrom'] == '2026-12-09T00:00:00Z'
    assert freq_call.params['measurementDateTimeTo'] == '2026-12-10T00:00:00Z'
