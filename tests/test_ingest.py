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
from gridpipe.storage import LocalStore
from tests.conftest import FIXTURES

NOW = datetime(2026, 12, 10, 1, 17, tzinfo=UTC)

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
    assert replay(settings, 'fuelhh', [original], conn=db_conn).rows_inserted == 960

    payload = json.loads(original.read_text())
    payload['data'][5]['generation'] += 250
    revised = tmp_path / 'revised.json.gz'
    revised.write_bytes(gzip.compress(json.dumps(payload).encode()))

    result = replay(settings, 'fuelhh', [original, revised], conn=db_conn)
    assert result.status == 'success'
    assert result.rows_inserted == 1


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
