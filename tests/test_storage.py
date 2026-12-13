from datetime import UTC, datetime

import pytest

from gridpipe.config import Settings
from gridpipe.storage import LocalStore, make_store, raw_key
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
