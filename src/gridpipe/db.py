"""Database connection, versioned migrations, and waiting for the server.

Connections read the standard libpq settings (PGHOST, PGUSER, ...) from the
environment. They use autocommit, and every unit of work that must happen
all-or-nothing is wrapped in an explicit `with conn.transaction():` block.
"""
from __future__ import annotations

import hashlib
import logging
import re
import time
from pathlib import Path

import psycopg
from psycopg import sql

logger = logging.getLogger(__name__)

MIGRATIONS_DIR = Path(__file__).parent / 'migrations'
MIGRATION_FILE = re.compile(r'^V(\d{3})__([a-z0-9_]+)\.sql$')
# Any fixed number works: it only has to be the same for every runner.
MIGRATION_LOCK_ID = 7_340_001


class MigrationError(Exception):
    pass


class LoginGuardError(Exception):
    """The run was started as the wrong login, after the switch to the pipeline login."""


# `COMMENT ON SCHEMA ops` holds the name of the pipeline login once the switch is done.
# It needs no migration. `setup-pipeline-login` and `set-github-login` write and clear it.
LOGIN_MARKER = 'gridpipe-login='


def read_login_marker(conn: psycopg.Connection) -> str | None:
    """The pipeline login this database was switched to, or None before the switch."""
    row = conn.execute(
        "SELECT pg_catalog.obj_description(oid, 'pg_namespace') FROM pg_catalog.pg_namespace "
        "WHERE nspname = 'ops'"
    ).fetchone()
    comment = row[0] if row else None
    if comment and comment.startswith(LOGIN_MARKER):
        return comment[len(LOGIN_MARKER):].strip() or None
    return None


def set_login_marker(conn: psycopg.Connection, login: str) -> bool:
    """Write the marker. False when there is no ops schema yet (a fresh database)."""
    if not conn.execute("SELECT 1 FROM pg_catalog.pg_namespace WHERE nspname = 'ops'").fetchone():
        return False
    conn.execute(
        sql.SQL('COMMENT ON SCHEMA ops IS {}').format(sql.Literal(LOGIN_MARKER + login))
    )
    return True


def clear_login_marker(conn: psycopg.Connection) -> bool:
    """Remove the marker (only ours: any other comment is left alone). True if it was there."""
    if read_login_marker(conn) is None:
        return False
    conn.execute('COMMENT ON SCHEMA ops IS NULL')
    return True


def check_pipeline_login(conn: psycopg.Connection) -> None:
    """After the switch, refuse any run that is not the pipeline login, or that has too much power.

    Before the switch (no marker) nothing changes. The run-time guard exists because the
    workflow files cannot say which login they use: only the variable PGUSER does.
    """
    name = read_login_marker(conn)
    if name is None:
        return
    user, powerful = conn.execute(
        'SELECT current_user, (SELECT rolcreaterole OR rolsuper FROM pg_catalog.pg_roles '
        'WHERE rolname = current_user)'
    ).fetchone()
    back = (
        'To go back to the admin login on purpose: disable the workflow, run '
        '`gridpipe --env-file .env.azure set-github-login --to admin`, then enable it '
        '(docs/RUNBOOK.md, "Go back to the admin login"). '
        'If the pipeline password may have leaked, rotate it instead '
        '(`setup-pipeline-login --rotate`): never fall back to the admin.'
    )
    if user != name:
        raise LoginGuardError(
            f'this database now belongs to the pipeline login {name}, but this run signed in '
            f'as {user}. {back}'
        )
    if powerful:
        raise LoginGuardError(
            f'{user} is the pipeline login but it has CREATEROLE or SUPERUSER, so it is not '
            f'the small login it should be. Fix it with `setup-pipeline-login` (repair). {back}'
        )


def connect() -> psycopg.Connection:
    return psycopg.connect(autocommit=True)


def _migration_files(directory: Path) -> list[tuple[int, str, Path]]:
    found: dict[int, tuple[int, str, Path]] = {}
    for path in sorted(directory.glob('*.sql')):
        match = MIGRATION_FILE.match(path.name)
        if not match:
            raise MigrationError(f'{path.name} is not named V<NNN>__<name>.sql')
        version = int(match.group(1))
        if version in found:
            raise MigrationError(f'Two migrations share version {version}')
        found[version] = (version, match.group(2), path)
    return [found[version] for version in sorted(found)]


def apply_migrations(conn: psycopg.Connection, directory: Path = MIGRATIONS_DIR) -> list[int]:
    """Apply the migrations not applied yet, in order. Returns their versions.

    Each file runs in its own transaction, together with the row that records
    it, so a file is either fully applied or not at all. A file that was
    applied and has since been edited is an error: fix forward with a new
    file instead.
    """
    check_pipeline_login(conn)
    files = _migration_files(directory)
    with conn.transaction():
        conn.execute('SELECT pg_advisory_xact_lock(%s)', (MIGRATION_LOCK_ID,))
        conn.execute('CREATE SCHEMA IF NOT EXISTS ops')
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS ops.schema_migrations (
                version     integer PRIMARY KEY,
                name        text NOT NULL,
                checksum    text NOT NULL,
                applied_at  timestamptz NOT NULL DEFAULT now()
            )
            """
        )
    applied = dict(conn.execute('SELECT version, checksum FROM ops.schema_migrations').fetchall())

    done: list[int] = []
    for version, name, path in files:
        sql = path.read_bytes()
        checksum = hashlib.sha256(sql).hexdigest()
        if version in applied:
            if applied[version] != checksum:
                raise MigrationError(
                    f'{path.name} was changed after it was applied. Add a new migration instead.'
                )
            continue
        with conn.transaction():
            conn.execute('SELECT pg_advisory_xact_lock(%s)', (MIGRATION_LOCK_ID,))
            already = conn.execute(
                'SELECT 1 FROM ops.schema_migrations WHERE version = %s', (version,)
            ).fetchone()
            if already:  # another runner applied it while we waited for the lock
                continue
            conn.execute(sql.decode('utf-8'))
            conn.execute(
                'INSERT INTO ops.schema_migrations (version, name, checksum) VALUES (%s, %s, %s)',
                (version, name, checksum),
            )
        logger.info('Applied migration %s', path.name)
        done.append(version)
    return done


def wait_for_db(timeout: float = 300, interval: float = 10) -> bool:
    """Try to connect until it works or the timeout passes.

    A new Azure firewall rule takes a little while to apply, so the first
    attempts after opening the firewall are often refused.
    """
    deadline = time.monotonic() + timeout
    attempt = 0
    while True:
        attempt += 1
        try:
            with psycopg.connect(connect_timeout=10) as conn:
                conn.execute('SELECT 1')
            logger.info('Database reachable after %d attempt(s)', attempt)
            return True
        except psycopg.OperationalError as exc:
            if time.monotonic() >= deadline:
                # Only the error type: the message can include the server name.
                logger.error('Database unreachable after %.0fs (%s)', timeout, type(exc).__name__)
                return False
            logger.info('Attempt %d: not reachable yet, retrying in %.0fs', attempt, interval)
            time.sleep(interval)
