from datetime import UTC, datetime

import pytest

from gridpipe.config import Settings
from gridpipe.storage import LocalStore, fetched_at_from_key, make_store, raw_key
from gridpipe.timeutil import Window


def test_raw_key_layout():
    key = raw_key(
        'fuelhh',
        datetime(2026, 12, 13, 5, 17, 3, tzinfo=UTC),
        Window(datetime(2026, 12, 12, 5, 0, tzinfo=UTC), datetime(2026, 12, 13, 5, 17, tzinfo=UTC)),
    )
    assert key == 'fuelhh/2026/12/13/051703_20261212T0500Z_20261213T0517Z.json.gz'


def test_local_store_round_trip(tmp_path):
    store = LocalStore(tmp_path)
    assert not store.exists('a/b/c.json.gz')
    store.put_bytes('a/b/c.json.gz', b'hello')
    assert store.exists('a/b/c.json.gz')
    assert store.get_bytes('a/b/c.json.gz') == b'hello'


def test_local_store_refuses_keys_outside_its_folder(tmp_path):
    with pytest.raises(ValueError):
        LocalStore(tmp_path).put_bytes('../escape.txt', b'x')


def test_make_store_local_uses_data_dir(tmp_path):
    store = make_store(Settings(data_dir=tmp_path))
    assert isinstance(store, LocalStore)
    assert store.root == tmp_path / 'raw'


# ------------------------------------------------- fetch time from a raw key


def test_fetch_time_round_trips_through_the_raw_key():
    fetched = datetime(2026, 12, 13, 5, 17, 3, tzinfo=UTC)
    window = Window(
        datetime(2026, 12, 12, 5, 0, tzinfo=UTC), datetime(2026, 12, 13, 5, 17, tzinfo=UTC)
    )
    assert fetched_at_from_key(raw_key('fuelhh', fetched, window)) == fetched


def test_fetch_time_is_read_from_a_windows_path():
    path = r'C:\raw-copy\fuelhh\2026\12\09\010203_20261208T0100Z_20261209T0117Z.json.gz'
    assert fetched_at_from_key(path) == datetime(2026, 12, 9, 1, 2, 3, tzinfo=UTC)


def test_fetch_time_is_read_from_a_decompressed_file():
    path = '/tmp/raw/fuelhh/2026/12/09/010203_20261208T0100Z_20261209T0117Z.json'
    assert fetched_at_from_key(path) == datetime(2026, 12, 9, 1, 2, 3, tzinfo=UTC)


def test_fetch_time_of_an_impossible_date_is_none():
    key = 'fuelhh/2026/02/30/250000_20260229T0000Z_20260301T0000Z.json.gz'
    assert fetched_at_from_key(key) is None


def test_fetch_time_of_a_plain_fixture_name_is_none():
    assert fetched_at_from_key('tests/fixtures/fuelhh_2026-12-09.json') is None
