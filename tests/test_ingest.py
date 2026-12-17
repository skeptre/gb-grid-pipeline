"""The whole ingest flow against a test database, with the APIs replaced by
recorded responses (httpx.MockTransport). No network is used."""
import gzip
import json
from datetime import UTC, date, datetime, timedelta

import httpx
import psycopg
import pytest

from gridpipe.config import Settings
from gridpipe.http import make_client
from gridpipe.ingest import GAP_MESSAGE, backfill, get_watermark, replay, run, set_watermark
from gridpipe.storage import LocalStore, fetched_at_from_key
from gridpipe.timeutil import to_utc_z
from tests.conftest import FIXTURES, fixture_json

NOW = datetime(2026, 12, 10, 1, 17, tzinfo=UTC)
T1 = datetime(2026, 12, 10, 1, 0, tzinfo=UTC)
T2 = datetime(2026, 12, 10, 2, 0, tzinfo=UTC)

RESPONSES = {
    '/bmrs/api/v1/datasets/FUELHH': 'fuelhh_2026-12-09.json',
    '/bmrs/api/v1/demand/outturn': 'demand_2026-12-09.json',
    '/bmrs/api/v1/datasets/WINDFOR': 'windfor_2026-12-12T00_12.json',
    '/bmrs/api/v1/datasets/FREQ': 'freq_2026-12-12T00_01.json',
}


def fake_api(broken: set[str] = frozenset(), *, fail_if=None, log=None):
    """Serve the recorded file for each endpoint. Endpoints in `broken` return 500.

    `fail_if(request)` makes single requests return 500. `log` collects every request.
    """

    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        name = 'carbon_regional' if path.startswith('/regional/') else path
        if log is not None:
            log.append(request)
        if name in broken or (fail_if is not None and fail_if(request)):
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
    # fuelhh moved to its newest loaded period, not to the run time.
    assert get_watermark(db_conn, 'fuelhh') == datetime(2026, 12, 9, 23, 30, tzinfo=UTC)
    assert get_watermark(db_conn, 'carbon_regional') is None

    row = db_conn.execute('SELECT status, error_message FROM ops.pipeline_runs').fetchone()
    assert row[0] == 'failed' and 'carbon_regional' in row[1]
    assert row[1].startswith('carbon_regional [api_error]: ')
    assert result.categories == {'carbon_regional': 'api_error'}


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
    assert result.categories == {'forced': 'other'}
    assert db_conn.execute(
        'SELECT error_message FROM ops.pipeline_runs'
    ).fetchone()[0].startswith('forced [other]: ')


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


def test_the_replay_command_refuses_a_plain_file_and_writes_no_run(
    db_conn, capsys, keep_process_state
):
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


# ------------------------------------------------- windows: order and isolation


def seeded_run(db_conn, tmp_path, source, high_water, **api):
    set_watermark(db_conn, source, high_water)
    return run(
        Settings(data_dir=tmp_path),
        now=NOW,
        sources=[source],
        client=fake_api(**api),
        store=LocalStore(tmp_path / 'raw'),
        conn=db_conn,
    )


def froms(log, path_end, name):
    return [r.url.params[name] for r in log if r.url.path.endswith(path_end)]


def test_windows_are_fetched_newest_first(db_conn, tmp_path):
    log = []
    result = seeded_run(db_conn, tmp_path, 'fuelhh', NOW - timedelta(hours=1), log=log)
    assert result.status == 'success'
    assert froms(log, 'FUELHH', 'settlementDateFrom') == ['2026-12-10', '2026-12-03']


def test_a_failing_older_window_does_not_block_new_data(db_conn, tmp_path, no_waiting):
    seeded = NOW - timedelta(hours=1)

    def old_fuelhh(request):
        return request.url.path.endswith('FUELHH') and (
            request.url.params['settlementDateFrom'] == '2026-12-03'
        )

    settings = Settings(data_dir=tmp_path)
    store = LocalStore(tmp_path / 'raw')
    set_watermark(db_conn, 'fuelhh', seeded)
    result = run(
        settings, now=NOW, client=fake_api(fail_if=old_fuelhh), store=store, conn=db_conn
    )
    assert result.status == 'failed'
    assert list(result.errors) == ['fuelhh']
    assert 'HTTP 500' in result.errors['fuelhh']
    assert db_conn.execute('SELECT count(*) FROM bronze.elexon_fuelhh').fetchone()[0] == 960
    assert get_watermark(db_conn, 'fuelhh') == seeded
    assert get_watermark(db_conn, 'carbon_regional') == NOW  # the other sources went on

    again = run(settings, now=NOW, client=fake_api(), store=store, conn=db_conn)
    assert again.status == 'success'


# Four one-day FREQ windows: the watermark is 3 days back and the look-back is 1 hour.
FREQ_SEED = NOW - timedelta(days=3)
FREQ_FROMS = [to_utc_z(FREQ_SEED - timedelta(hours=1) + timedelta(days=i)) for i in range(4)]


def test_two_failures_in_a_row_stop_the_source(db_conn, tmp_path, no_waiting):
    log = []
    newest_two = set(FREQ_FROMS[2:])
    result = seeded_run(
        db_conn, tmp_path, 'freq', FREQ_SEED, log=log,
        fail_if=lambda r: r.url.params['measurementDateTimeFrom'] in newest_two,
    )
    assert result.status == 'failed'
    asked = froms(log, 'FREQ', 'measurementDateTimeFrom')
    assert set(asked) == newest_two  # the 2 older windows were never asked for
    assert '2 of 4 windows failed, 2 skipped' in result.errors['freq']
    assert 'HTTP 500' in result.errors['freq']
    assert get_watermark(db_conn, 'freq') == FREQ_SEED


def test_one_failure_then_success_continues(db_conn, tmp_path, no_waiting):
    # Newest-first order: window 3 loads, window 2 fails, then 1 and 0 are still asked for.
    log = []
    result = seeded_run(
        db_conn, tmp_path, 'freq', FREQ_SEED, log=log,
        fail_if=lambda r: r.url.params['measurementDateTimeFrom'] == FREQ_FROMS[2],
    )
    assert result.status == 'failed'
    assert set(froms(log, 'FREQ', 'measurementDateTimeFrom')) == set(FREQ_FROMS)
    assert 'HTTP 500' in result.errors['freq']
    assert 'skipped' not in result.errors['freq']
    assert 'windows failed' not in result.errors['freq']
    assert db_conn.execute('SELECT count(*) FROM bronze.elexon_freq').fetchone()[0] == 241
    assert get_watermark(db_conn, 'freq') == FREQ_SEED


# ------------------------------------------- the watermark follows the data


def clock_api(handler):
    return make_client(httpx.MockTransport(handler))


def test_a_stalled_feed_is_fetched_again_from_where_its_data_stopped(db_conn, tmp_path):
    """FREQ stops at 10:00 (the feed is late). The watermark must stay at the data."""
    day = datetime(2026, 12, 12, tzinfo=UTC)
    feed = {'ends': day.replace(hour=10)}
    asked = []

    def handler(request: httpx.Request) -> httpx.Response:
        start = datetime.fromisoformat(request.url.params['measurementDateTimeFrom'])
        end = datetime.fromisoformat(request.url.params['measurementDateTimeTo'])
        asked.append(request.url.params['measurementDateTimeFrom'])
        data = []
        moment = start
        while moment <= min(end, feed['ends']):
            data.append({
                'dataset': 'FREQ', 'measurementTime': to_utc_z(moment), 'frequency': 50.0,
            })
            moment += timedelta(seconds=15)
        return httpx.Response(200, json={'data': data})

    settings = Settings(data_dir=tmp_path)
    store = LocalStore(tmp_path / 'raw')

    def at(hour):
        return run(settings, now=day.replace(hour=hour, minute=17), sources=['freq'],
                   client=clock_api(handler), store=store, conn=db_conn)

    set_watermark(db_conn, 'freq', day.replace(hour=9, minute=30))
    assert at(10).status == 'success'
    assert get_watermark(db_conn, 'freq') == day.replace(hour=10)

    assert at(11).status == 'success'
    assert get_watermark(db_conn, 'freq') == day.replace(hour=10)
    assert asked[-1] == '2026-12-12T09:00:00Z'  # one hour before where the data stopped

    feed['ends'] = day.replace(hour=12, minute=59, second=45)
    assert at(13).status == 'success'
    count = db_conn.execute(
        'SELECT count(*) FROM bronze.elexon_freq WHERE measurement_time >= %s '
        'AND measurement_time < %s',
        (day.replace(hour=10), day.replace(hour=13)),
    ).fetchone()[0]
    assert count == 720


def test_an_empty_reply_does_not_move_the_watermark(db_conn, tmp_path):
    seeded = NOW - timedelta(hours=1)
    set_watermark(db_conn, 'windfor', seeded)

    def empty(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={'data': []})

    result = run(Settings(data_dir=tmp_path), now=NOW, sources=['windfor'],
                 client=clock_api(empty), store=LocalStore(tmp_path / 'raw2'), conn=db_conn)
    assert result.status == 'success'
    assert get_watermark(db_conn, 'windfor') == seeded


def test_forecast_watermark_is_still_the_run_time(db_conn, tmp_path):
    result = run(Settings(data_dir=tmp_path), now=NOW, sources=['carbon_regional'],
                 client=fake_api(), store=LocalStore(tmp_path / 'raw'), conn=db_conn)
    assert result.status == 'success'
    assert get_watermark(db_conn, 'carbon_regional') == NOW


# ------------------------------------------------------------------ the gap


def empty_api(request: httpx.Request) -> httpx.Response:
    return httpx.Response(200, json={'data': []})


def test_no_new_data_for_14_days_fails_the_run(db_conn, tmp_path):
    seeded = NOW - timedelta(days=20)
    set_watermark(db_conn, 'freq', seeded)
    settings = Settings(data_dir=tmp_path)
    store = LocalStore(tmp_path / 'raw')
    for _ in range(2):
        result = run(settings, now=NOW, sources=['freq'], client=clock_api(empty_api),
                     store=store, conn=db_conn)
        assert result.status == 'failed'
        assert result.errors == {'freq': GAP_MESSAGE}
        assert result.categories == {'freq': 'gap'}
        assert get_watermark(db_conn, 'freq') == seeded
    assert last_run_row(db_conn)[2] == f'freq [gap]: {GAP_MESSAGE}'


def test_the_gap_clears_once_data_arrives(db_conn, tmp_path):
    later = datetime(2026, 12, 12, 2, 17, tzinfo=UTC)  # after the FREQ fixture's last reading
    set_watermark(db_conn, 'freq', later - timedelta(days=20))
    settings = Settings(data_dir=tmp_path)
    store = LocalStore(tmp_path / 'raw')

    def go():
        return run(settings, now=later, sources=['freq'], client=fake_api(), store=store,
                   conn=db_conn)

    first = go()
    assert first.errors == {'freq': GAP_MESSAGE}
    assert db_conn.execute('SELECT count(*) FROM bronze.elexon_freq').fetchone()[0] == 241
    assert get_watermark(db_conn, 'freq') == datetime(2026, 12, 12, 1, 0, tzinfo=UTC)

    assert go().status == 'success'


def test_a_real_error_wins_over_the_gap_message(db_conn, tmp_path, no_waiting):
    set_watermark(db_conn, 'freq', NOW - timedelta(days=20))
    result = run(Settings(data_dir=tmp_path), now=NOW, sources=['freq'],
                 client=fake_api(broken={'/bmrs/api/v1/datasets/FREQ'}),
                 store=LocalStore(tmp_path / 'raw'), conn=db_conn)
    assert 'HTTP 500' in result.errors['freq']
    assert GAP_MESSAGE not in result.errors['freq']
    assert result.categories == {'freq': 'api_error'}


# ----------------------------------------------- every run ends with a status


def last_run_row(conn):
    return conn.execute(
        'SELECT status, finished_at, error_message FROM ops.pipeline_runs '
        'ORDER BY run_id DESC LIMIT 1'
    ).fetchone()


def interrupt(*args, **kwargs):
    raise KeyboardInterrupt


def test_an_interrupted_run_is_recorded_as_failed(db_conn, tmp_path, monkeypatch):
    monkeypatch.setattr('gridpipe.ingest.ingest_windows', interrupt)
    with pytest.raises(KeyboardInterrupt):
        run(Settings(data_dir=tmp_path), now=NOW, client=fake_api(),
            store=LocalStore(tmp_path / 'raw'), conn=db_conn)
    status, finished_at, message = last_run_row(db_conn)
    assert status == 'failed' and finished_at is not None
    assert 'interrupted' in message
    assert message.startswith('run [interrupted]: ')


def test_an_interrupted_backfill_is_recorded_as_failed(db_conn, tmp_path, monkeypatch):
    monkeypatch.setattr('gridpipe.ingest.ingest_windows', interrupt)
    with pytest.raises(KeyboardInterrupt):
        backfill(Settings(data_dir=tmp_path), date(2026, 12, 8), date(2026, 12, 9),
                 client=fake_api(), store=LocalStore(tmp_path / 'raw'), conn=db_conn)
    status, finished_at, message = last_run_row(db_conn)
    assert status == 'failed' and finished_at is not None
    assert 'interrupted' in message


def test_an_error_after_loading_does_not_leave_the_run_running(db_conn, tmp_path, monkeypatch):
    def broken(*args, **kwargs):
        raise RuntimeError('watermark write failed')

    monkeypatch.setattr('gridpipe.ingest.set_watermark', broken)
    with pytest.raises(RuntimeError):
        run(Settings(data_dir=tmp_path), now=NOW, client=fake_api(),
            store=LocalStore(tmp_path / 'raw'), conn=db_conn)
    status, finished_at, message = last_run_row(db_conn)
    assert status == 'failed' and finished_at is not None
    assert 'watermark write failed' in message
    assert message.startswith('run [other]: ')


# ----------------------------------------- windows closest to now; future records


def test_far_future_forecast_windows_cannot_stop_todays_window(db_conn, tmp_path, no_waiting):
    log = []

    def far_future(request):
        return request.url.path.split('/')[-2] >= '2026-12-12'  # the 2 furthest windows

    result = seeded_run(
        db_conn, tmp_path, 'carbon_regional', NOW - timedelta(hours=2), log=log, fail_if=far_future
    )
    starts = sorted({r.url.path.split('/')[-2] for r in log})
    assert starts[0] == '2026-12-09T21:17Z'  # today's window was asked for
    assert len(starts) == 5
    assert db_conn.execute('SELECT count(*) FROM bronze.carbon_regional').fetchone()[0] > 0
    assert 'HTTP 500' in result.errors['carbon_regional']


def test_the_window_containing_now_is_asked_for_first():
    from gridpipe.ingest import closest_to_now_first, plan_windows
    from gridpipe.sources import SOURCES

    windows, _ = plan_windows(SOURCES['carbon_regional'], NOW - timedelta(hours=2), NOW)
    ordered = closest_to_now_first(windows, NOW)
    assert ordered[0].start <= NOW <= ordered[0].end
    assert [w.start for w in ordered[1:]] == sorted(w.start for w in ordered[1:])


def test_a_record_dated_in_the_future_does_not_move_the_watermark(db_conn, tmp_path):
    day = datetime(2026, 12, 12, tzinfo=UTC)
    asked = []

    def handler(request: httpx.Request) -> httpx.Response:
        start = datetime.fromisoformat(request.url.params['measurementDateTimeFrom'])
        asked.append(request.url.params['measurementDateTimeFrom'])
        data, moment = [], start
        while moment <= day.replace(hour=9):
            data.append({'dataset': 'FREQ', 'measurementTime': to_utc_z(moment),
                         'frequency': 50.0})
            moment += timedelta(minutes=15)
        data.append({'dataset': 'FREQ', 'measurementTime': to_utc_z(day + timedelta(days=2)),
                     'frequency': 50.0})  # a bad record, two days ahead
        return httpx.Response(200, json={'data': data})

    settings = Settings(data_dir=tmp_path)
    store = LocalStore(tmp_path / 'raw')
    set_watermark(db_conn, 'freq', day.replace(hour=8, minute=30))
    for hour in (12, 13):
        result = run(settings, now=day.replace(hour=hour, minute=17), sources=['freq'],
                     client=clock_api(handler), store=store, conn=db_conn)
        assert result.status == 'success'
        assert get_watermark(db_conn, 'freq') == day.replace(hour=9)
    assert asked[-1] == '2026-12-12T08:00:00Z'  # the next run asks from before the data's end


def newest_in(fixture, column):
    from gridpipe.timeutil import parse_utc

    return max(parse_utc(r[column]) for r in fixture_json(fixture)['data'])


def test_each_source_watermark_is_its_newest_data_time(db_conn, tmp_path):
    later = datetime(2026, 12, 13, tzinfo=UTC)  # after every recorded response
    result = run(Settings(data_dir=tmp_path), now=later, sources=['fuelhh', 'demand', 'windfor'],
                 client=fake_api(), store=LocalStore(tmp_path / 'raw'), conn=db_conn)
    assert result.status == 'success'
    assert get_watermark(db_conn, 'fuelhh') == newest_in('fuelhh_2026-12-09.json', 'startTime')
    assert get_watermark(db_conn, 'demand') == newest_in('demand_2026-12-09.json', 'startTime')
    assert get_watermark(db_conn, 'windfor') == newest_in(
        'windfor_2026-12-12T00_12.json', 'publishTime'
    )
    assert newest_in('windfor_2026-12-12T00_12.json', 'publishTime') != newest_in(
        'windfor_2026-12-12T00_12.json', 'startTime'
    )  # the test can tell the two columns apart


def test_the_watermark_is_the_newest_time_across_all_windows(db_conn, tmp_path):
    ends = NOW - timedelta(minutes=30)
    times = []

    def handler(request: httpx.Request) -> httpx.Response:
        start = datetime.fromisoformat(request.url.params['measurementDateTimeFrom'])
        end = datetime.fromisoformat(request.url.params['measurementDateTimeTo'])
        data, moment = [], start
        while moment <= min(end, ends):
            times.append(moment)
            data.append({'dataset': 'FREQ', 'measurementTime': to_utc_z(moment),
                         'frequency': 50.0})
            moment += timedelta(minutes=5)
        return httpx.Response(200, json={'data': data})

    set_watermark(db_conn, 'freq', FREQ_SEED)  # 4 one-day windows
    result = run(Settings(data_dir=tmp_path), now=NOW, sources=['freq'],
                 client=clock_api(handler), store=LocalStore(tmp_path / 'raw'), conn=db_conn)
    assert result.status == 'success' and result.sources[0].windows == 4
    assert get_watermark(db_conn, 'freq') == max(times)
    assert max(times) > NOW - timedelta(hours=1)  # it comes from the newest window


# ------------------------------------------------- errors carry a fixed category


def test_a_failed_source_is_tagged_with_its_category(db_conn, tmp_path, no_waiting):
    run(Settings(data_dir=tmp_path), now=NOW, sources=['carbon_regional', 'fuelhh'],
        client=fake_api(broken={'carbon_regional'}), store=LocalStore(tmp_path / 'raw'),
        conn=db_conn)
    message = last_run_row(db_conn)[2]
    assert message.startswith('carbon_regional [api_error]: ')
    assert 'first: FetchError: ' in message
    assert 'fuelhh' not in message


def test_a_store_failure_is_tagged_storage(db_conn, tmp_path, monkeypatch):
    def cannot_save(self, key, data):
        raise OSError('disk full')

    monkeypatch.setattr(LocalStore, 'put_bytes', cannot_save)
    result = run(Settings(data_dir=tmp_path), now=NOW, sources=['freq'], client=fake_api(),
                 store=LocalStore(tmp_path / 'raw'), conn=db_conn)
    assert result.categories == {'freq': 'storage'}
    message = last_run_row(db_conn)[2]
    assert message.startswith('freq [storage]: ')
    assert 'first: OSError: disk full' in message


def test_a_response_in_the_wrong_shape_is_tagged_bad_response(db_conn, tmp_path):
    def wrong_shape(request):
        return httpx.Response(200, json={'unexpected': []})

    result = run(Settings(data_dir=tmp_path), now=NOW, sources=['freq'],
                 client=make_client(httpx.MockTransport(wrong_shape)),
                 store=LocalStore(tmp_path / 'raw'), conn=db_conn)
    assert result.categories == {'freq': 'bad_response'}


def test_a_database_failure_while_loading_is_tagged_database(db_conn, tmp_path, monkeypatch):
    def refuses(*args, **kwargs):
        raise psycopg.OperationalError('server closed the connection')

    monkeypatch.setattr('gridpipe.ingest.load_batch', refuses)
    result = run(Settings(data_dir=tmp_path), now=NOW, sources=['freq'], client=fake_api(),
                 store=LocalStore(tmp_path / 'raw'), conn=db_conn)
    assert result.categories == {'freq': 'database'}


def test_with_several_failed_windows_the_first_failure_gives_the_category(
    db_conn, tmp_path, no_waiting
):
    newest_two = set(FREQ_FROMS[2:])
    result = seeded_run(
        db_conn, tmp_path, 'freq', FREQ_SEED,
        fail_if=lambda r: r.url.params['measurementDateTimeFrom'] in newest_two,
    )
    assert result.categories == {'freq': 'api_error'}
    assert last_run_row(db_conn)[2].startswith('freq [api_error]: 2 of 4 windows failed')


class BrokenStore(LocalStore):
    def put_bytes(self, key, data):
        raise OSError('disk full')


def test_the_category_comes_from_the_first_failed_window_not_the_last(
    db_conn, tmp_path, no_waiting
):
    # Newest window first: its fetch fails (api_error); the next window is fetched fine
    # but cannot be saved (storage). The run reports the first one.
    set_watermark(db_conn, 'freq', FREQ_SEED)
    newest = FREQ_FROMS[3]
    result = run(
        Settings(data_dir=tmp_path), now=NOW, sources=['freq'],
        client=fake_api(fail_if=lambda r: r.url.params['measurementDateTimeFrom'] == newest),
        store=BrokenStore(tmp_path / 'raw'), conn=db_conn,
    )
    assert result.categories == {'freq': 'api_error'}
    assert last_run_row(db_conn)[2].startswith('freq [api_error]: 2 of 4 windows failed')


def test_a_bug_in_our_own_code_is_not_blamed_on_the_data_service(db_conn, tmp_path, monkeypatch):
    def bad_key(*args, **kwargs):
        raise ValueError('our bug')

    monkeypatch.setattr('gridpipe.ingest.raw_key', bad_key)
    result = run(Settings(data_dir=tmp_path), now=NOW, sources=['freq'], client=fake_api(),
                 store=LocalStore(tmp_path / 'raw'), conn=db_conn)
    assert result.categories == {'freq': 'other'}


def test_a_type_error_in_the_loader_is_other_not_database(db_conn, tmp_path, monkeypatch):
    def bad_load(*args, **kwargs):
        raise TypeError('our bug')

    monkeypatch.setattr('gridpipe.ingest.load_batch', bad_load)
    result = run(Settings(data_dir=tmp_path), now=NOW, sources=['freq'], client=fake_api(),
                 store=LocalStore(tmp_path / 'raw'), conn=db_conn)
    assert result.categories == {'freq': 'other'}
