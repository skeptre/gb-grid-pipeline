"""`gridpipe replay` refuses unsafe or confusing input BEFORE a run is recorded,
and loads files in the order they were fetched. Also: documented limits."""
import gzip
import json
import os
from datetime import UTC, datetime, timedelta

import pytest

from gridpipe.config import Settings
from gridpipe.ingest import replay, start_run
from gridpipe.load import load_batch
from gridpipe.sources import SOURCES
from tests.conftest import FIXTURES, fixture_json

SETTINGS = Settings()
TAIL = '_20261208T0000Z_20261209T0000Z.json.gz'


def payload(delta=0):
    data = fixture_json('fuelhh_2026-12-09.json')
    for record in data['data']:
        if record['fuelType'] == 'WIND' and record['settlementPeriod'] == 1:
            record['generation'] += delta
    return data


def stamped(root, source, hhmmss, delta=0, day='2026/12/09', name=None, data=None):
    path = root / source / day / (name or f'{hhmmss}{TAIL}')
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(gzip.compress(json.dumps(data or payload(delta)).encode()))
    return path


def runs(conn):
    return conn.execute('SELECT count(*) FROM ops.pipeline_runs').fetchone()[0]


def refused(conn, paths, match, **kwargs):
    with pytest.raises(ValueError, match=match):
        replay(SETTINGS, 'fuelhh', paths, conn=conn, **kwargs)
    assert runs(conn) == 0
    assert conn.execute('SELECT count(*) FROM bronze.elexon_fuelhh').fetchone()[0] == 0


# ------------------------------------------------------- what may be loaded


def test_a_symbolic_link_inside_a_folder_is_refused(db_conn, tmp_path):
    real = stamped(tmp_path / 'real', 'fuelhh', '010000')
    folder = tmp_path / 'raw'
    link = folder / 'fuelhh' / '2026' / '12' / '09' / f'020000{TAIL}'
    link.parent.mkdir(parents=True)
    os.symlink(real, link)
    refused(db_conn, [folder], 'symbolic link')


def test_a_linked_folder_is_not_followed(db_conn, tmp_path):
    stamped(tmp_path / 'elsewhere', 'fuelhh', '020000', 500)  # would add a version
    folder = tmp_path / 'raw'
    stamped(folder, 'fuelhh', '010000')
    os.symlink(tmp_path / 'elsewhere', folder / 'linked')
    result = replay(SETTINGS, 'fuelhh', [folder], conn=db_conn)
    assert result.rows_inserted == 960  # only the file inside the folder


def test_a_symbolic_link_given_directly_is_refused(db_conn, tmp_path):
    real = stamped(tmp_path / 'real', 'fuelhh', '010000')
    link = tmp_path / f'020000{TAIL}'
    os.symlink(real, link)
    refused(db_conn, [link], 'symbolic link')


def test_a_missing_file_is_refused(db_conn, tmp_path):
    refused(db_conn, [tmp_path / f'010000{TAIL}'], 'does not exist')


def test_a_directory_named_like_a_file_is_not_a_regular_file(db_conn, tmp_path):
    odd = tmp_path / 'fuelhh' / '2026' / '12' / '09' / f'010000{TAIL}'
    odd.mkdir(parents=True)
    # Given directly it is a folder with nothing in it; either way: refused.
    refused(db_conn, [odd], 'no .json|regular file')


# ---------------------------------------------------------- source and time


def test_a_file_from_another_sources_folder_is_refused(db_conn, tmp_path):
    other = stamped(tmp_path, 'demand', '010000')
    refused(db_conn, [other], "'demand'")
    refused(db_conn, [tmp_path / 'demand'], "'demand'")


def test_a_file_from_the_right_sources_folder_is_accepted(db_conn, tmp_path):
    path = stamped(tmp_path, 'fuelhh', '010000')
    assert replay(SETTINGS, 'fuelhh', [path], conn=db_conn).rows_inserted == 960


def test_a_fetch_time_in_the_future_is_refused(db_conn, tmp_path):
    future = stamped(tmp_path, 'fuelhh', '010000', day='2099/01/01')
    refused(db_conn, [future], 'future')


def test_a_fetched_at_in_the_future_is_refused(db_conn):
    plain = FIXTURES / 'fuelhh_2026-12-09.json'
    soon = datetime.now(UTC) + timedelta(minutes=10)
    refused(db_conn, [plain], 'future', fetched_at=soon)


def test_a_fetched_at_a_minute_ahead_is_fine(db_conn):
    plain = FIXTURES / 'fuelhh_2026-12-09.json'
    ahead = datetime.now(UTC) + timedelta(minutes=1)
    assert replay(SETTINGS, 'fuelhh', [plain], conn=db_conn, fetched_at=ahead).status == 'success'


def test_upper_case_extensions_are_found_and_read(db_conn, tmp_path):
    folder = tmp_path / 'fuelhh' / '2026' / '12' / '09'
    path = stamped(tmp_path, 'fuelhh', '010000', name=f'010000{TAIL}'.upper())
    assert path.name.endswith('.JSON.GZ')
    result = replay(SETTINGS, 'fuelhh', [folder], conn=db_conn)
    assert result.rows_inserted == 960
    fetched = db_conn.execute('SELECT DISTINCT fetched_at FROM bronze.elexon_fuelhh').fetchall()
    assert fetched == [(datetime(2026, 12, 9, 1, 0, tzinfo=UTC),)]


def test_a_windows_style_path_gives_its_fetch_time(db_conn, tmp_path):
    # On this system a file name can hold backslashes, so this is a real file whose
    # path reads like the one a Windows download makes.
    name = 'fuelhh\\2026\\12\\09\\010203' + TAIL
    path = tmp_path / name
    path.write_bytes(gzip.compress(json.dumps(payload()).encode()))
    replay(SETTINGS, 'fuelhh', [path], conn=db_conn)
    fetched = db_conn.execute('SELECT DISTINCT fetched_at FROM bronze.elexon_fuelhh').fetchall()
    assert fetched == [(datetime(2026, 12, 9, 1, 2, 3, tzinfo=UTC),)]


def test_replaying_the_same_stamped_file_twice_adds_nothing(db_conn, tmp_path):
    path = stamped(tmp_path, 'fuelhh', '010000')
    assert replay(SETTINGS, 'fuelhh', [path], conn=db_conn).rows_inserted == 960
    assert replay(SETTINGS, 'fuelhh', [path], conn=db_conn).rows_inserted == 0
    assert db_conn.execute('SELECT count(*) FROM bronze.elexon_fuelhh').fetchone()[0] == 960


# ---------------------------------------------------------------- the order


def test_all_files_are_loaded_in_fetch_time_order_across_arguments(db_conn, tmp_path):
    late = stamped(tmp_path / 'one', 'fuelhh', '030000', 100)
    early = stamped(tmp_path / 'two', 'fuelhh', '010000')
    middle = stamped(tmp_path / 'two', 'fuelhh', '020000', 50)

    # Given as: the late file's folder first, then the early files.
    replay(SETTINGS, 'fuelhh', [tmp_path / 'one', middle, early], conn=db_conn)

    rows = db_conn.execute('SELECT raw_key FROM ops.ingest_batches ORDER BY batch_id')
    keys = [r[0] for r in rows]
    assert keys == [str(early), str(middle), str(late)]


def test_a_value_that_comes_back_in_one_replay_call_is_stored_in_order(db_conn, tmp_path):
    # A at 01:00, B at 02:00, A at 03:00, given in a scrambled order.
    files = [
        stamped(tmp_path, 'fuelhh', '030000', 0),
        stamped(tmp_path, 'fuelhh', '010000', 0),
        stamped(tmp_path, 'fuelhh', '020000', 500),
    ]
    result = replay(SETTINGS, 'fuelhh', files, conn=db_conn)
    assert result.rows_inserted == 960 + 1 + 1
    newest = db_conn.execute(
        "SELECT generation_mw FROM bronze.elexon_fuelhh WHERE settlement_period = 1 "
        "AND fuel_type = 'WIND' ORDER BY fetched_at DESC, id DESC LIMIT 1"
    ).fetchone()[0]
    original = next(r['generation'] for r in fixture_json('fuelhh_2026-12-09.json')['data']
                    if r['fuelType'] == 'WIND' and r['settlementPeriod'] == 1)
    assert newest == original


# -------------------------------------------------- limits that are documented

FUELHH = SOURCES['fuelhh']


def load_one(conn, generation, fetched_at):
    record = next(r for r in fixture_json('fuelhh_2026-12-09.json')['data']
                  if r['fuelType'] == 'WIND')
    parsed = FUELHH.parse({'data': [dict(record, generation=generation)]})
    return load_batch(conn, FUELHH, start_run(conn, 'manual'), None, 'k', 'sha', 200, parsed,
                      fetched_at=fetched_at).inserted


def newest(conn):
    return conn.execute(
        'SELECT generation_mw FROM bronze.elexon_fuelhh ORDER BY fetched_at DESC, id DESC LIMIT 1'
    ).fetchone()[0]


def test_known_limit_a_b_a_in_the_same_second_stores_the_third_value_once_only(db_conn):
    t = datetime(2026, 12, 9, 1, 0, tzinfo=UTC)
    assert load_one(db_conn, 100, t) == 1  # A
    assert load_one(db_conn, 200, t) == 1  # B, the same second
    assert load_one(db_conn, 100, t) == 0  # A again: (key, second, A) already exists
    assert newest(db_conn) == 200  # so B stays the newest


def test_known_limit_single_files_loaded_out_of_time_order_in_separate_calls(db_conn):
    t1, t2, t3 = (datetime(2026, 12, 9, h, 0, tzinfo=UTC) for h in (1, 2, 3))
    assert load_one(db_conn, 100, t1) == 1  # A at 01:00
    assert load_one(db_conn, 100, t3) == 0  # A at 03:00 looks unchanged: nothing stored
    assert load_one(db_conn, 200, t2) == 1  # B at 02:00 arrives late
    assert newest(db_conn) == 200  # B shows, although A was fetched last
