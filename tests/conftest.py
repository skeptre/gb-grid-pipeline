import json
import os
from pathlib import Path

import pytest

FIXTURES = Path(__file__).parent / 'fixtures'
REPO_ROOT = Path(__file__).resolve().parents[1]

# Every schema the pipeline creates. Tests drop them all before each test.
PIPELINE_SCHEMAS = ('ops', 'bronze', 'silver', 'gold', 'intermediate', 'dq_failures')


def fixture_json(name: str):
    return json.loads((FIXTURES / name).read_text(encoding='utf-8'))


def _unavailable(reason: str):
    if os.environ.get('GRIDPIPE_REQUIRE_DB') == '1':
        pytest.fail(reason, pytrace=False)
    pytest.skip(reason)


def _test_connection():
    """A connection to a database whose name ends with _test, or skip.

    The tests drop and recreate every pipeline schema. The _test rule makes
    sure they can never do that to a real database.

    With GRIDPIPE_REQUIRE_DB=1 (set in CI) a missing database fails the test
    instead of skipping it, so a broken CI setup cannot pass silently.
    """
    name = os.environ.get('PGDATABASE', '')
    if not name.endswith('_test'):
        _unavailable('Set PGDATABASE to a database whose name ends with _test')
    import psycopg

    try:
        return psycopg.connect(autocommit=True, connect_timeout=5)
    except psycopg.OperationalError as exc:
        _unavailable(f'PostgreSQL not reachable ({type(exc).__name__})')


@pytest.fixture
def clean_db():
    conn = _test_connection()
    conn.execute(f'DROP SCHEMA IF EXISTS {", ".join(PIPELINE_SCHEMAS)} CASCADE')
    yield conn
    conn.close()


@pytest.fixture
def db_conn(clean_db):
    from gridpipe.db import apply_migrations

    apply_migrations(clean_db)
    return clean_db


@pytest.fixture
def keep_process_state():
    """gridpipe.cli.main() sets the SIGTERM handler and log levels for the whole
    process. Put them back after the test."""
    import logging
    import signal

    root, azure = logging.getLogger(), logging.getLogger('azure')
    saved = (signal.getsignal(signal.SIGTERM), root.level, azure.level)
    yield
    signal.signal(signal.SIGTERM, saved[0])
    root.setLevel(saved[1])
    azure.setLevel(saved[2])
