from pathlib import Path

import pytest

from gridpipe.config import ALL_SOURCES, load_env_file, load_settings, parse_sources


def test_defaults():
    settings = load_settings({})
    assert settings.store == 'local'
    assert settings.sources == ALL_SOURCES
    assert settings.elexon_base_url == 'https://data.elexon.co.uk/bmrs/api/v1'


def test_azure_store_needs_an_account():
    with pytest.raises(ValueError, match='AZURE_STORAGE_ACCOUNT'):
        load_settings({'GRIDPIPE_STORE': 'azure'})
    settings = load_settings({'GRIDPIPE_STORE': 'azure', 'AZURE_STORAGE_ACCOUNT': 'acct'})
    assert settings.azure_account == 'acct'
    assert settings.azure_container == 'raw'


def test_parse_sources():
    assert parse_sources('fuelhh, freq') == ('fuelhh', 'freq')
    assert parse_sources('all') == ALL_SOURCES
    with pytest.raises(ValueError, match='Unknown'):
        parse_sources('fuelhh,nope')


def test_env_file_does_not_override_existing_values(tmp_path: Path):
    path = tmp_path / '.env'
    path.write_text('# comment\nPGHOST=from-file\nPGUSER=grid\n\n', encoding='utf-8')
    env = {'PGHOST': 'already-set'}
    load_env_file(path, env)
    assert env == {'PGHOST': 'already-set', 'PGUSER': 'grid'}


def test_read_env_file_only_reads(tmp_path: Path):
    from gridpipe.config import read_env_file

    path = tmp_path / '.env'
    path.write_text('# c\nPGHOST = h \nPGUSER=u=v\nbad line\n\n', encoding='utf-8')
    assert read_env_file(path) == {'PGHOST': 'h', 'PGUSER': 'u=v'}
