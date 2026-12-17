"""Settings, read from environment variables.

The database is not configured here: psycopg and dbt both read the standard
libpq variables (PGHOST, PGPORT, PGUSER, PGPASSWORD, PGDATABASE, PGSSLMODE)
by themselves, so there is only one place to set them.
"""
from __future__ import annotations

import os
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path

ALL_SOURCES: tuple[str, ...] = ('fuelhh', 'demand', 'windfor', 'freq', 'carbon_regional')


@dataclass(frozen=True)
class Settings:
    store: str = 'local'
    data_dir: Path = Path('data')
    azure_account: str | None = None
    azure_container: str = 'raw'
    sources: tuple[str, ...] = ALL_SOURCES
    elexon_base_url: str = 'https://data.elexon.co.uk/bmrs/api/v1'
    carbon_base_url: str = 'https://api.carbonintensity.org.uk'


def parse_sources(text: str | None) -> tuple[str, ...]:
    """'fuelhh, freq' -> ('fuelhh', 'freq'). Empty or 'all' -> every source."""
    if not text or text.strip().lower() == 'all':
        return ALL_SOURCES
    names = tuple(name.strip() for name in text.split(',') if name.strip())
    unknown = [name for name in names if name not in ALL_SOURCES]
    if unknown:
        raise ValueError(
            f'Unknown source(s): {", ".join(unknown)}. Choose from: {", ".join(ALL_SOURCES)}'
        )
    return names


def _url(env: Mapping[str, str], name: str, default: str) -> str:
    return (env.get(name, '').strip() or default).rstrip('/')


def load_settings(env: Mapping[str, str] = os.environ) -> Settings:
    store = env.get('GRIDPIPE_STORE', 'local').strip().lower() or 'local'
    if store not in ('local', 'azure'):
        raise ValueError(f'GRIDPIPE_STORE must be local or azure, not {store!r}')
    azure_account = env.get('AZURE_STORAGE_ACCOUNT', '').strip() or None
    if store == 'azure' and not azure_account:
        raise ValueError('GRIDPIPE_STORE=azure needs AZURE_STORAGE_ACCOUNT')
    defaults = Settings()
    return Settings(
        store=store,
        data_dir=Path(env.get('GRIDPIPE_DATA_DIR', '').strip() or defaults.data_dir),
        azure_account=azure_account,
        azure_container=env.get('AZURE_STORAGE_CONTAINER', '').strip() or defaults.azure_container,
        sources=parse_sources(env.get('GRIDPIPE_SOURCES')),
        elexon_base_url=_url(env, 'ELEXON_BASE_URL', defaults.elexon_base_url),
        carbon_base_url=_url(env, 'CARBON_BASE_URL', defaults.carbon_base_url),
    )


def read_env_file(path: Path) -> dict[str, str]:
    """The KEY=VALUE lines of a file. Blank lines and # comments are skipped.

    Only reads: nothing is put into the environment.
    """
    values: dict[str, str] = {}
    for raw in Path(path).read_text(encoding='utf-8').splitlines():
        line = raw.strip()
        if not line or line.startswith('#') or '=' not in line:
            continue
        key, value = line.split('=', 1)
        values[key.strip()] = value.strip()
    return values


def load_env_file(path: Path, env: dict[str, str] | None = None) -> None:
    """Read KEY=VALUE lines into the environment. Blank lines and # comments are skipped.

    Values already set in the environment win, so a CI variable is never
    replaced by a file on disk.
    """
    target = os.environ if env is None else env
    for key, value in read_env_file(path).items():
        target.setdefault(key, value)


# The settings that decide which database, and who signs in.
DATABASE_KEYS = (
    'PGHOST', 'PGPORT', 'PGUSER', 'PGPASSWORD', 'PGDATABASE', 'PGSSLMODE', 'PGSERVICE', 'PGOPTIONS',
)


def env_conflicts(file_values: Mapping[str, str], environ: Mapping[str, str]) -> list[str]:
    """Where the shell already holds a different database setting than the file.

    `--env-file` never overrides the shell (see load_env_file). So a window that
    still holds the admin's settings would quietly run a command meant for the
    pipeline login, or the other way round. A password is never shown.
    """
    found = []
    for key in DATABASE_KEYS:
        if key in file_values and key in environ and environ[key] != file_values[key]:
            if key == 'PGPASSWORD':
                found.append('a different PGPASSWORD than the file')
            else:
                found.append(f'{key}={environ[key]} (the file says {key}={file_values[key]})')
    return found
