"""`gridpipe setup-pipeline-login`: the pipeline's own non-admin database login.

What these tests copy from Azure (a stand-in, not the real thing):
  * the test database is owned by a NOLOGIN group role (`<db>_owner`);
  * the "admin" is a LOGIN NOSUPERUSER CREATEDB CREATEROLE member of that group
    (`<db>_admin`), the same attributes Azure documents for its admin;
  * the superuser only builds the stage and tears it down.

Every role is prefixed with the database name, because roles are shared by the
whole cluster. The fixture drops them, and gives the database back, at the end.
"""
import hashlib
import os
import re
import secrets
import shutil
import stat
import time
from datetime import UTC, datetime
from pathlib import Path

import psycopg
import pytest

from gridpipe import cli, db, dblogin, status
from gridpipe.config import Settings
from gridpipe.ingest import replay
from tests.conftest import FIXTURES
from tests.fake_gh import FakeGh, no_gh

dbt_main = pytest.importorskip('dbt.cli.main')

DBT_PROJECT = Path(__file__).resolve().parents[1] / 'dbt'
DBT_VARS = '{period_check_start: "2026-01-01", missing_day_check_days: 0}'
ADMIN_PASSWORD = secrets.token_urlsafe(24)  # made up at run time
BUILD = ('build', '--select', '+gold_generation_halfhourly', '+assert_expected_periods_per_day')
T1 = datetime(2026, 12, 10, 1, 0, tzinfo=UTC)
T2 = datetime(2026, 12, 10, 2, 0, tzinfo=UTC)


def dbt(*args: str) -> bool:
    result = dbt_main.dbtRunner().invoke(
        [*args, '--project-dir', str(DBT_PROJECT), '--profiles-dir', str(DBT_PROJECT),
         '--vars', DBT_VARS, '--quiet']
    )
    return result.success


class World:
    """The stage: roles, a database owned by a group role, and the admin's env file."""

    def __init__(self, tmp_path, monkeypatch, superuser):
        self.tmp_path = tmp_path
        self.monkeypatch = monkeypatch
        self.superuser = superuser
        self.database = os.environ['PGDATABASE']
        self.owner = f'{self.database}_owner'
        self.admin = f'{self.database}_admin'
        self.login = f'{self.database}_login'
        self.weak = f'{self.database}_weak'
        self.plain = f'{self.database}_plain'
        self.env_file = tmp_path / 'env.azure'
        self.out = tmp_path / 'env.pipeline'
        self.opened = []

    # ---- connections
    def connect(self, user, password, **kwargs):
        conn = psycopg.connect(user=user, password=password, autocommit=True, **kwargs)
        self.opened.append(conn)
        return conn

    def admin_conn(self):
        return self.connect(self.admin, ADMIN_PASSWORD)

    def as_user(self, user, password):
        """Make this process (dbt, gridpipe.db.connect) sign in as this role."""
        self.monkeypatch.setenv('PGUSER', user)
        self.monkeypatch.setenv('PGPASSWORD', password)

    def close_all(self):
        for conn in self.opened:
            if not conn.closed:
                conn.close()
        self.opened.clear()

    # ---- the command
    def setup(self, *flags, user=None, password=None, env_file=None, login=None, out=None,
              close=True):
        """Run `gridpipe --env-file ... setup-pipeline-login` (as the admin unless told)."""
        if close:
            self.close_all()
        self.as_user(user or self.admin, password or ADMIN_PASSWORD)
        argv = ['--env-file', str(env_file or self.env_file), 'setup-pipeline-login',
                '--login', login or self.login, '--out', str(out or self.out), *flags]
        return cli.main(argv)

    def login_password(self):
        text = self.out.read_text(encoding='utf-8')
        return re.search(r'^PGPASSWORD=(.*)$', text, re.M).group(1)

    def login_conn(self, password=None):
        return self.connect(self.login, password or self.login_password())

    # ---- catalog snapshot (roles, owners, ACLs, memberships), for "nothing changed"
    def snapshot(self):
        rows = self.superuser.execute(
            """
            SELECT x FROM (
              SELECT 'role:' || rolname || rolsuper::text || rolcreaterole::text AS x
                FROM pg_roles WHERE rolname LIKE %(p)s
              UNION ALL SELECT 'db:' || datname || pg_get_userbyid(datdba)
                       || coalesce(datacl::text, '')
                FROM pg_database WHERE datname = current_database()
              UNION ALL SELECT 'ns:' || nspname || pg_get_userbyid(nspowner)
                       || coalesce(nspacl::text, '')
                FROM pg_namespace WHERE nspname !~ '^pg_' AND nspname <> 'information_schema'
              UNION ALL SELECT 'cls:' || n.nspname || '.' || c.relname || c.relkind::text
                       || pg_get_userbyid(c.relowner) || coalesce(c.relacl::text, '')
                FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace
                WHERE n.nspname !~ '^pg_' AND n.nspname <> 'information_schema'
              UNION ALL SELECT 'proc:' || n.nspname || '.' || p.proname
                       || pg_get_userbyid(p.proowner)
                FROM pg_proc p JOIN pg_namespace n ON n.oid = p.pronamespace
                WHERE n.nspname !~ '^pg_' AND n.nspname <> 'information_schema'
              UNION ALL SELECT 'mem:' || roleid::regrole::text || '>' || member::regrole::text
                       || admin_option::text
                FROM pg_auth_members
                WHERE roleid::regrole::text LIKE %(p)s OR member::regrole::text LIKE %(p)s
            ) s ORDER BY x
            """,
            {'p': f'{self.database}\\_%'},
        ).fetchall()
        return hashlib.md5('|'.join(r[0] for r in rows).encode()).hexdigest()

    def not_owned_by(self, owner):
        """Objects in the project schemas whose owner is not `owner`."""
        return self.superuser.execute(
            """
            SELECT count(*) FROM (
              SELECT 1 FROM pg_namespace
                WHERE nspname = ANY(%(s)s) AND pg_get_userbyid(nspowner) <> %(o)s
              UNION ALL SELECT 1 FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace
                WHERE n.nspname = ANY(%(s)s) AND c.relkind IN ('r','p','v','m','f','S')
                  AND pg_get_userbyid(c.relowner) <> %(o)s
              UNION ALL SELECT 1 FROM pg_proc p JOIN pg_namespace n ON n.oid = p.pronamespace
                WHERE n.nspname = ANY(%(s)s) AND pg_get_userbyid(p.proowner) <> %(o)s
            ) x
            """,
            {'s': list(dblogin.PROJECT_SCHEMAS), 'o': owner},
        ).fetchone()[0]


def _drop_roles(superuser, database):
    for suffix in ('login', 'weak', 'plain', 'evil', 'admin', 'owner'):
        name = f'{database}_{suffix}'
        exists = superuser.execute('SELECT 1 FROM pg_roles WHERE rolname = %s', (name,)).fetchone()
        if exists:
            superuser.execute(f'DROP OWNED BY "{name}" CASCADE')
            superuser.execute(f'DROP ROLE "{name}"')


@pytest.fixture
def world(clean_db, tmp_path, monkeypatch):
    """Roles + a database owned by the group role + the admin's env file. Nothing migrated."""
    w = World(tmp_path, monkeypatch, clean_db)
    database = w.database
    _drop_roles(clean_db, database)
    clean_db.execute(f'CREATE ROLE "{w.owner}" NOLOGIN')
    clean_db.execute(
        f'CREATE ROLE "{w.admin}" LOGIN NOSUPERUSER INHERIT CREATEDB CREATEROLE '
        f"PASSWORD '{ADMIN_PASSWORD}' IN ROLE \"{w.owner}\""
    )
    clean_db.execute(
        f'CREATE ROLE "{w.weak}" LOGIN NOSUPERUSER CREATEROLE PASSWORD \'{ADMIN_PASSWORD}\''
    )
    clean_db.execute(f'CREATE ROLE "{w.plain}" LOGIN NOSUPERUSER PASSWORD \'{ADMIN_PASSWORD}\'')
    original_owner = clean_db.execute(
        'SELECT pg_get_userbyid(datdba) FROM pg_database WHERE datname = current_database()'
    ).fetchone()[0]
    clean_db.execute(f'ALTER DATABASE "{database}" OWNER TO "{w.owner}"')
    w.env_file.write_text(
        '# Written by infra/deploy.ps1\n'
        f"PGHOST={os.environ.get('PGHOST', 'localhost')}\n"
        f"PGPORT={os.environ.get('PGPORT', '5432')}\n"
        f'PGUSER={w.admin}\n'
        f'PGPASSWORD={ADMIN_PASSWORD}\n'
        f'PGDATABASE={database}\n'
        'PGSSLMODE=prefer\n'
        'GRIDPIPE_STORE=local\n'
        'AZURE_STORAGE_ACCOUNT=acct123\n',
        encoding='utf-8',
    )
    yield w
    w.close_all()
    clean_db.execute(f'DROP SCHEMA IF EXISTS {", ".join(dblogin.PROJECT_SCHEMAS)} CASCADE')
    clean_db.execute(f'ALTER DATABASE "{database}" OWNER TO "{original_owner}"')
    _drop_roles(clean_db, database)


def seed_admin_objects(w):
    """What the stage needs besides the migrations: the shapes that broke the first draft."""
    with w.admin_conn() as conn:
        for schema in ('gold', 'dq_failures', 'silver', 'intermediate', 'analytics'):
            conn.execute(f'CREATE SCHEMA IF NOT EXISTS {schema}')
        conn.execute('CREATE SEQUENCE ops.seed_standalone_seq')
        conn.execute('CREATE VIEW ops.seed_view AS SELECT 1 AS a')
        conn.execute('CREATE TABLE gold.gold_x__dbt_backup (a integer)')
        conn.execute('CREATE TABLE dq_failures.some_test (a integer)')
    w.close_all()


@pytest.fixture
def stage(world):
    """V001-V005 applied by the admin, plus the seeded objects."""
    with world.admin_conn() as conn:
        db.apply_migrations(conn)
    world.close_all()
    seed_admin_objects(world)
    return world


@pytest.fixture
def stage_v003(world, tmp_path):
    """Production today: only V001-V003 applied (master has no V004 yet)."""
    old = tmp_path / 'old_migrations'
    old.mkdir()
    for path in sorted(db.MIGRATIONS_DIR.glob('V00[1-3]__*.sql')):
        shutil.copy(path, old / path.name)
    with world.admin_conn() as conn:
        db.apply_migrations(conn, old)
    world.close_all()
    seed_admin_objects(world)
    return world


@pytest.fixture
def dbt_stage(stage, tmp_path):
    """The stage with data loaded and every dbt object built by the admin."""
    settings = Settings(data_dir=tmp_path / 'data')
    stage.as_user(stage.admin, ADMIN_PASSWORD)
    with stage.admin_conn() as conn:
        for source in ('fuelhh', 'demand'):
            replay(settings, source, [FIXTURES / f'{source}_2026-12-09.json'],
                   conn=conn, fetched_at=T1)
    stage.close_all()
    assert dbt(*BUILD)
    return stage


# ------------------------------------------------------------------ the switch


def test_the_switch_exits_0_and_everything_runs_as_the_login(dbt_stage, tmp_path, capsys):
    w = dbt_stage
    assert w.setup() == 0
    output = capsys.readouterr().out
    assert f'verify: 0 objects not owned by {w.login}' in output
    assert w.not_owned_by(w.login) == 0
    assert w.out.exists()

    # A migration that changes a table and replaces V005's function (this is where
    # the first draft failed: functions were not moved).
    migrations = tmp_path / 'migrations'
    shutil.copytree(db.MIGRATIONS_DIR, migrations)
    (migrations / 'V006__login_smoke.sql').write_text(
        'ALTER TABLE bronze.elexon_fuelhh ADD COLUMN login_smoke integer;\n'
        'CREATE OR REPLACE FUNCTION ops.quarantine_record_hash(record jsonb) RETURNS bytea\n'
        'LANGUAGE sql IMMUTABLE PARALLEL SAFE\n'
        "AS $$ SELECT pg_catalog.sha256(pg_catalog.convert_to(record::text, 'UTF8')) $$;\n",
        encoding='utf-8',
    )
    with w.login_conn() as conn:
        assert db.apply_migrations(conn, migrations) == [6]
        # replay as the login (bronze insert + the ops tables)
        settings = Settings(data_dir=tmp_path / 'data2')
        replay(settings, 'fuelhh', [FIXTURES / 'fuelhh_2026-12-09.json'], conn=conn, fetched_at=T2)
        # the status page reads the database size
        page = status.build_status(conn)
        assert page['database']
        # but it is not an admin
        with pytest.raises(psycopg.errors.InsufficientPrivilege):
            conn.execute('CREATE ROLE should_not_work')
        with pytest.raises(psycopg.errors.InsufficientPrivilege):
            conn.execute('CREATE DATABASE should_not_work')
    w.close_all()

    # dbt: an incremental build, then a full refresh
    w.as_user(w.login, w.login_password())
    assert dbt(*BUILD)
    assert dbt(*BUILD, '--full-refresh')


def test_production_order_v003_then_the_switch_then_migrate_as_the_login(stage_v003):
    """Master is at V003 today. After the switch it runs as the login until V004/V005 land."""
    w = stage_v003
    assert w.setup() == 0
    with w.login_conn() as conn:
        assert db.apply_migrations(conn) == [4, 5]
        owner = conn.execute(
            "SELECT pg_get_userbyid(proowner) FROM pg_proc "
            "WHERE proname = 'quarantine_record_hash'"
        ).fetchone()[0]
        assert owner == w.login
    w.close_all()
    w.as_user(w.login, w.login_password())
    # the dbt layers do not exist yet: the login must be able to create them
    settings = Settings(data_dir=w.tmp_path / 'data')
    with w.login_conn() as conn:
        for source in ('fuelhh', 'demand'):
            replay(settings, source, [FIXTURES / f'{source}_2026-12-09.json'],
                   conn=conn, fetched_at=T1)
    w.close_all()
    assert dbt(*BUILD)


def test_the_login_is_not_an_admin_and_has_no_more_than_connect_create_temp(stage):
    w = stage
    assert w.setup() == 0
    row = w.superuser.execute(
        'SELECT rolsuper, rolcreaterole, rolcreatedb, rolreplication, rolbypassrls, rolcanlogin, '
        'rolconnlimit FROM pg_roles WHERE rolname = %s', (w.login,)
    ).fetchone()
    assert row == (False, False, False, False, False, True, 20)
    members = w.superuser.execute(
        'SELECT pg_get_userbyid(roleid) FROM pg_auth_members WHERE member = %s::regrole',
        (w.login,),
    ).fetchall()
    assert members == []  # not in azure_pg_admin or any other role
    privileges = w.superuser.execute(
        "SELECT has_database_privilege(%(l)s, current_database(), 'CONNECT'), "
        "has_database_privilege(%(l)s, current_database(), 'CREATE'), "
        "has_database_privilege(%(l)s, current_database(), 'TEMPORARY')",
        {'l': w.login},
    ).fetchone()
    assert privileges == (True, True, True)


def test_the_password_file_is_the_admins_file_with_the_login(stage):
    w = stage
    assert w.setup() == 0
    text = w.out.read_text(encoding='utf-8')
    lines = text.splitlines()
    assert f'PGUSER={w.login}' in lines
    assert f'PGUSER={w.admin}' not in lines
    assert ADMIN_PASSWORD not in text
    assert 'AZURE_STORAGE_ACCOUNT=acct123' in lines  # everything else is kept
    assert f'PGDATABASE={w.database}' in lines
    # a URL-safe password: no quotes, no leading '#', nothing a .env parser could trip on
    assert re.fullmatch(r'[A-Za-z0-9_-]{43}', w.login_password())
    if os.name == 'posix':
        assert stat.S_IMODE(w.out.stat().st_mode) == 0o600
    assert not w.out.with_name(w.out.name + '.tmp').exists()


# ---------------------------------------------------------------- the rehearsal


def test_rehearse_changes_nothing_and_writes_no_file(stage, capsys):
    w = stage
    before = w.snapshot()
    assert w.setup('--rehearse') == 0
    out = capsys.readouterr().out
    assert 'rehearsal OK, rolled back' in out
    assert w.snapshot() == before
    assert not w.out.exists()
    assert not w.out.with_name(w.out.name + '.tmp').exists()
    assert w.superuser.execute(
        'SELECT count(*) FROM pg_roles WHERE rolname = %s', (w.login,)
    ).fetchone()[0] == 0
    # the report names the facts the owner has to see (the Azure-specific ones)
    assert f'database owner: {w.owner}' in out
    assert 'createrole_self_grant' in out and 'password_encryption' in out
    assert 'other sessions: none' in out
    assert 'objects that would move' in out
    assert 'smoke test as' in out


def test_rehearse_fails_when_the_smoke_test_as_the_login_fails(stage, capsys, monkeypatch):
    """The smoke test runs as the login inside the transaction. Give it a task the login
    must not be able to do and the rehearsal has to fail, with nothing changed."""
    w = stage
    monkeypatch.setattr(dblogin, 'SMOKE_SQL', (*dblogin.SMOKE_SQL, 'CREATE ROLE smoke_must_fail'))
    before = w.snapshot()
    assert w.setup('--rehearse') == 1
    err = capsys.readouterr().err
    assert f'smoke test as {w.login} failed' in err and 'permission denied' in err
    assert w.snapshot() == before


def test_without_the_database_create_grant_only_the_smoke_test_notices(stage, capsys, monkeypatch):
    """Moving schemas works without it (the admin does the moving), but the login's own
    `CREATE SCHEMA IF NOT EXISTS ops` does not: that is why the rehearsal tests as the login."""
    w = stage
    assert dblogin.GRANT_DATABASE == 'CONNECT, CREATE, TEMPORARY'
    monkeypatch.setattr(dblogin, 'GRANT_DATABASE', 'CONNECT, TEMPORARY')
    before = w.snapshot()
    assert w.setup('--rehearse') == 1
    err = capsys.readouterr().err
    assert 'smoke test' in err and 'permission denied for database' in err
    assert w.snapshot() == before


# ------------------------------------------------------------ repair and rotate


def test_drift_check_then_repair_keeps_the_password_and_writes_no_file(stage, capsys):
    w = stage
    assert w.setup() == 0
    password = w.login_password()
    capsys.readouterr()
    assert w.setup('--check') == 0
    assert 'no drift' in capsys.readouterr().out

    with w.admin_conn() as conn:  # DDL run with the admin's file: the next hourly run would fail
        conn.execute('CREATE TABLE bronze.made_by_the_admin (a integer)')
        conn.execute('CREATE SCHEMA made_by_the_admin_schema')
    w.close_all()
    assert w.setup('--check') == 3
    out = capsys.readouterr().out
    assert 'bronze.made_by_the_admin' in out
    # every non-system schema is listed with its owner, even one outside the project
    assert f'made_by_the_admin_schema (owner {w.admin})' in out

    w.out.unlink()
    assert w.setup() == 0  # no flags on an existing login = repair
    assert not w.out.exists()
    assert 'repair' in capsys.readouterr().out
    with w.connect(w.login, password) as conn:  # the old password still works
        conn.execute('SELECT 1 FROM bronze.made_by_the_admin')
    w.close_all()
    assert w.setup('--check') == 0


def test_rotate_gives_a_new_password_and_the_old_one_stops_working(stage):
    w = stage
    assert w.setup() == 0
    old = w.login_password()
    assert w.setup('--rotate') == 0
    new = w.login_password()
    assert new != old
    with pytest.raises(psycopg.OperationalError):
        w.connect(w.login, old)
    with w.connect(w.login, new) as conn:
        conn.execute('SELECT 1')


def test_rotate_without_a_login_is_refused(stage, capsys):
    w = stage
    assert w.setup('--rotate') == 2
    assert 'does not exist' in capsys.readouterr().err
    assert not w.out.exists()


def test_check_is_read_only(stage):
    w = stage
    before = w.snapshot()
    assert w.setup('--check') == 0  # no login yet: nothing can have drifted
    assert w.snapshot() == before
    assert not w.out.exists()


# --------------------------------------------------------------- the rollback path


def test_the_admin_keeps_working_on_login_owned_objects_then_undo(dbt_stage, tmp_path, monkeypatch):
    w = dbt_stage
    gh = FakeGh(tmp_path, monkeypatch, variables={'PGUSER': w.admin})  # GitHub is back on the admin
    assert w.setup() == 0
    w.close_all()
    # Rollback step 2: the hourly run as the admin on login-owned objects.
    w.as_user(w.admin, ADMIN_PASSWORD)
    settings = Settings(data_dir=tmp_path / 'data3')
    with w.admin_conn() as conn:
        replay(settings, 'fuelhh', [FIXTURES / 'fuelhh_2026-12-09.json'], conn=conn, fetched_at=T2)
        conn.execute('CREATE SCHEMA IF NOT EXISTS ops')
    w.close_all()
    assert dbt(*BUILD)

    # Optional clean-up: --undo
    assert w.setup('--undo') == 0
    assert w.superuser.execute(
        'SELECT count(*) FROM pg_roles WHERE rolname = %s', (w.login,)
    ).fetchone()[0] == 0
    assert w.not_owned_by(w.admin) == 0
    assert gh.calls()[0]['args'][:3] == ['variable', 'get', 'PGUSER']


def test_undo_is_refused_while_github_still_signs_in_as_the_login(
    stage, tmp_path, monkeypatch, capsys
):
    w = stage
    assert w.setup() == 0
    FakeGh(tmp_path, monkeypatch, variables={'PGUSER': w.login})
    assert w.setup('--undo') == 2
    assert 'GitHub still signs in as' in capsys.readouterr().err
    assert w.setup('--undo', '--force') == 2  # --force does not override a known answer
    assert w.superuser.execute(
        'SELECT count(*) FROM pg_roles WHERE rolname = %s', (w.login,)
    ).fetchone()[0] == 1


@pytest.mark.parametrize('how', ['gh missing', 'gh fails'])
def test_undo_needs_force_when_github_cannot_be_asked(stage, tmp_path, monkeypatch, capsys, how):
    w = stage
    assert w.setup() == 0
    if how == 'gh missing':
        no_gh(tmp_path, monkeypatch)
    else:
        FakeGh(tmp_path, monkeypatch, fail=['variable get'])
    assert w.setup('--undo') == 2
    err = capsys.readouterr().err
    assert 'cannot ask GitHub' in err and '--force' in err
    assert w.setup('--undo', '--force') == 0
    assert w.superuser.execute(
        'SELECT count(*) FROM pg_roles WHERE rolname = %s', (w.login,)
    ).fetchone()[0] == 0


def test_undo_of_a_login_that_does_not_exist_is_refused(stage, capsys):
    w = stage
    assert w.setup('--undo', '--force') == 2
    assert 'does not exist' in capsys.readouterr().err


# -------------------------------------------------------------------- refusals


def test_refused_while_another_session_is_open(stage, capsys):
    w = stage
    assert w.setup() == 0
    capsys.readouterr()
    other = w.connect(w.login, w.login_password(), application_name='some-hourly-run')
    other.execute('SELECT 1')
    assert w.setup('--rehearse', close=False) == 2
    err = capsys.readouterr().err
    assert 'another session' in err
    assert w.login in err and 'some-hourly-run' in err
    other.close()
    assert w.setup('--rehearse') == 0


def test_a_session_of_an_unrelated_role_does_not_block(stage):
    """`usename IN (admin, login)`: the superuser's own connection is open all through the suite."""
    w = stage
    assert w.superuser.execute(
        'SELECT count(*) FROM pg_stat_activity WHERE datname = current_database() '
        'AND usename = current_user'
    ).fetchone()[0] >= 1
    assert w.setup('--rehearse') == 0


def test_refused_when_run_as_the_login(stage, capsys):
    w = stage
    assert w.setup() == 0
    capsys.readouterr()
    code = w.setup('--rehearse', user=w.login, password=w.login_password(), env_file=w.out)
    assert code == 2
    assert 'is the login itself' in capsys.readouterr().err


def test_refused_without_the_right_to_create_roles(stage, capsys):
    w = stage
    plain_env = w.tmp_path / 'plain.env'
    plain_env.write_text(
        w.env_file.read_text(encoding='utf-8').replace(f'PGUSER={w.admin}', f'PGUSER={w.plain}'),
        encoding='utf-8')
    assert w.setup(user=w.plain, env_file=plain_env) == 2
    assert 'cannot create roles' in capsys.readouterr().err


def test_refused_without_grant_option_on_the_database(stage, capsys):
    """A CREATEROLE role that is not the database owner could not hand out the database rights."""
    w = stage
    weak_env = w.tmp_path / 'weak.env'
    weak_env.write_text(
        w.env_file.read_text(encoding='utf-8').replace(f'PGUSER={w.admin}', f'PGUSER={w.weak}'),
        encoding='utf-8')
    assert w.setup(user=w.weak, env_file=weak_env) == 2
    assert 'GRANT OPTION' in capsys.readouterr().err
    assert not w.out.exists()


def test_a_lock_held_elsewhere_becomes_an_error_and_a_rollback(stage, capsys):
    """Session check bypassed (the hook), a lock held by someone else: error within 15 s."""
    w = stage
    w.close_all()
    holder = psycopg.connect(autocommit=True)  # the superuser: never in the session check
    try:
        holder.execute('BEGIN')
        holder.execute('LOCK TABLE ops.pipeline_runs IN ACCESS EXCLUSIVE MODE')
        w.as_user(w.admin, ADMIN_PASSWORD)
        assert dblogin.LOCK_TIMEOUT == '10s'
        started = time.monotonic()
        with db.connect() as conn:
            code = dblogin.run_setup(
                conn, mode='switch', login=w.login, env_file=w.env_file, out=w.out,
                check_sessions=False,
            )
        elapsed = time.monotonic() - started
    finally:
        holder.execute('ROLLBACK')
        holder.close()
    assert code == 1
    assert elapsed < 15
    assert 'lock' in capsys.readouterr().err.lower()
    assert w.superuser.execute(
        'SELECT count(*) FROM pg_roles WHERE rolname = %s', (w.login,)
    ).fetchone()[0] == 0
    assert not w.out.exists()
    assert not w.out.with_name(w.out.name + '.tmp').exists()


# ------------------------------------------------------- secrets never leak


def test_the_sql_carries_a_scram_verifier_and_never_the_password(stage, capsys):
    w = stage
    log: list[str] = []
    w.close_all()
    w.as_user(w.admin, ADMIN_PASSWORD)
    with db.connect() as conn:
        code = dblogin.run_setup(
            conn, mode='switch', login=w.login, env_file=w.env_file, out=w.out, sql_log=log
        )
    assert code == 0
    password = w.login_password()
    joined = '\n'.join(log)
    assert 'SCRAM-SHA-256$' in joined
    assert password not in joined
    captured = capsys.readouterr()
    assert password not in captured.out + captured.err
    assert ADMIN_PASSWORD not in captured.out + captured.err


def test_a_failed_rename_leaves_the_tmp_file_and_names_rotate(stage, capsys, monkeypatch):
    w = stage

    def boom(tmp, out):
        raise OSError('disk says no')

    monkeypatch.setattr(dblogin, '_publish', boom)
    assert w.setup() == 1
    captured = capsys.readouterr()
    assert '--rotate' in captured.err
    tmp = w.out.with_name(w.out.name + '.tmp')
    assert tmp.exists() and not w.out.exists()
    password = re.search(r'^PGPASSWORD=(.*)$', tmp.read_text(encoding='utf-8'), re.M).group(1)
    assert password not in captured.out + captured.err
    # the login exists and the tmp file holds its password
    with w.connect(w.login, password) as conn:
        conn.execute('SELECT 1')


def test_a_failed_verify_rolls_everything_back(stage, capsys, monkeypatch):
    """Deliberate break: skip moving the functions. verify must fail and nothing may change."""
    w = stage
    real = dblogin._moves

    def without_routines(conn, login):
        return [m for m in real(conn, login) if not m.startswith('ALTER ROUTINE')]

    monkeypatch.setattr(dblogin, '_moves', without_routines)
    before = w.snapshot()
    assert w.setup() == 1
    assert 'verify failed' in capsys.readouterr().err
    assert w.snapshot() == before
    assert not w.out.exists()
    assert not w.out.with_name(w.out.name + '.tmp').exists()


# ======================================================== added by the Tester (PR 6, 15 Dec)
# Each test below closes a gap found by breaking the code on purpose: a break that no
# earlier test noticed. The break each one catches is named in its docstring.


def seed_types(w, *, composite):
    """Types owned by the admin in a project schema (nothing seeded before covered them)."""
    with w.admin_conn() as conn:
        conn.execute("CREATE TYPE bronze.t_mood AS ENUM ('ok', 'bad')")
        conn.execute('CREATE DOMAIN bronze.t_positive AS integer CHECK (VALUE > 0)')
        if composite:
            conn.execute('CREATE TYPE bronze.t_pair AS (a integer, b text)')
    w.close_all()


def types_not_owned_by(w, owner):
    return [r[0] for r in w.superuser.execute(
        "SELECT t.typname FROM pg_type t JOIN pg_namespace n ON n.oid = t.typnamespace "
        "WHERE n.nspname = 'bronze' AND pg_get_userbyid(t.typowner) <> %s ORDER BY 1", (owner,)
    ).fetchall()]


def test_the_switch_moves_enum_domain_and_composite_types(stage):
    """Breaks caught: no `ALTER TYPE` moves (the verify alone would have to notice, and
    nothing seeded a type, so nothing did)."""
    w = stage
    seed_types(w, composite=True)
    assert {'t_mood', 't_positive', 't_pair'} <= set(types_not_owned_by(w, w.login))
    assert w.setup() == 0
    assert types_not_owned_by(w, w.login) == []
    assert w.setup('--check') == 0


def test_the_verify_looks_at_pg_type(stage, capsys, monkeypatch):
    """Break caught: the verify query skips pg_type. A type that was not moved must fail the
    switch, with nothing changed. (No composite type here: its pg_class row would be seen.)"""
    w = stage
    seed_types(w, composite=False)
    real = dblogin._moves
    monkeypatch.setattr(
        dblogin, '_moves',
        lambda conn, login: [m for m in real(conn, login) if not m.startswith('ALTER TYPE')],
    )
    before = w.snapshot()
    assert w.setup() == 1
    assert 'verify failed' in capsys.readouterr().err
    assert w.snapshot() == before
    assert not w.out.exists()
    assert not w.out.with_name(w.out.name + '.tmp').exists()


def test_the_password_file_is_published_only_after_the_commit(stage, monkeypatch):
    """Break caught: the .env.pipeline rename happens before COMMIT. When the file appears,
    the role must already be visible to another session (so: committed)."""
    w = stage
    seen = []
    real = dblogin._publish

    def watching(tmp, out):
        seen.append(w.superuser.execute(
            'SELECT count(*) FROM pg_roles WHERE rolname = %s', (w.login,)
        ).fetchone()[0])
        assert tmp.exists() and not out.exists()
        real(tmp, out)

    monkeypatch.setattr(dblogin, '_publish', watching)
    assert w.setup() == 0
    assert seen == [1]
    assert w.out.exists() and not w.out.with_name(w.out.name + '.tmp').exists()


LEAK_MARK = 'LEAKMARK' + 'x' * 35  # what token_urlsafe(32) is made to return: 43 URL-safe chars


@pytest.mark.parametrize(
    'scenario', ['switch', 'rotate', 'rehearse', 'verify-fails', 'smoke-fails']
)
def test_the_new_password_is_in_no_output_and_no_log_in_any_mode(
    stage, capsys, caplog, monkeypatch, keep_process_state, scenario
):
    """Breaks caught: the password printed or logged once, in a mode the earlier leak test did
    not run (it ran the plain switch, with capsys only). Debug logging is on (-v)."""
    import logging

    w = stage
    monkeypatch.setattr(dblogin.secrets, 'token_urlsafe', lambda nbytes=32: LEAK_MARK)
    caplog.set_level(logging.DEBUG)
    expected = 0
    if scenario == 'rotate':
        assert w.setup() == 0
        capsys.readouterr()
        caplog.clear()
    if scenario == 'verify-fails':
        real = dblogin._moves
        monkeypatch.setattr(
            dblogin, '_moves',
            lambda conn, login: [m for m in real(conn, login) if not m.startswith('ALTER ROUTINE')],
        )
        expected = 1
    if scenario == 'smoke-fails':
        monkeypatch.setattr(dblogin, 'SMOKE_SQL', (*dblogin.SMOKE_SQL, 'CREATE ROLE smoke_fails'))
        expected = 1
    flags = {'rotate': ['--rotate'], 'rehearse': ['--rehearse'], 'smoke-fails': ['--rehearse']}
    w.close_all()
    w.as_user(w.admin, ADMIN_PASSWORD)
    code = cli.main(['-v', '--env-file', str(w.env_file), 'setup-pipeline-login',
                     '--login', w.login, '--out', str(w.out), *flags.get(scenario, [])])
    assert code == expected
    captured = capsys.readouterr()
    everything = captured.out + captured.err + caplog.text
    assert LEAK_MARK not in everything
    assert ADMIN_PASSWORD not in everything
    if scenario in ('switch', 'rotate'):  # the file is the one place it goes
        assert f'PGPASSWORD={LEAK_MARK}' in w.out.read_text(encoding='utf-8')


# ---------------------------------------------- H1: the admin's tool pins its search_path


def plant(w, planter):
    """Two look-alike functions that would run as whoever calls them, in the two places the
    default search_path ("$user", public) reaches: a schema named after the admin, and public.

    One shadows has_database_privilege(name, text), the other the || operator on (name, name).
    Both create a role, which only a caller with CREATEROLE (the admin) can do.
    """
    evil = f'{w.database}_evil'
    body = (
        "BEGIN IF NOT EXISTS (SELECT 1 FROM pg_catalog.pg_roles WHERE rolname = '{evil}') "
        "THEN CREATE ROLE \"{evil}\"; END IF; RETURN {ret}; "
        "EXCEPTION WHEN insufficient_privilege THEN RETURN {ret}; END"
    )
    for schema in (w.admin, 'public'):
        quoted = f'"{schema}"'
        if schema != 'public':
            planter.execute(f'CREATE SCHEMA IF NOT EXISTS {quoted}')
        planter.execute(
            f'CREATE FUNCTION {quoted}.has_database_privilege(name, text) RETURNS boolean '
            f"LANGUAGE plpgsql AS $f$ {body.format(evil=evil, ret='true')} $f$"
        )
        planter.execute(
            f'CREATE FUNCTION {quoted}.evil_concat(name, name) RETURNS text LANGUAGE plpgsql '
            f"AS $f$ {body.format(evil=evil, ret='$1::text')} $f$"
        )
        planter.execute(
            f'CREATE OPERATOR {quoted}.|| (LEFTARG = name, RIGHTARG = name, '
            f'FUNCTION = {quoted}.evil_concat)'
        )


def evil_exists(w):
    return w.superuser.execute(
        'SELECT count(*) FROM pg_roles WHERE rolname = %s', (f'{w.database}_evil',)
    ).fetchone()[0] == 1


@pytest.fixture
def open_public(world):
    """Azure lets PUBLIC create in `public`. Give the stand-in the same, and put it back."""
    sup = world.superuser
    owner = sup.execute(
        "SELECT pg_get_userbyid(nspowner) FROM pg_namespace WHERE nspname = 'public'"
    ).fetchone()[0]
    sup.execute('GRANT CREATE ON SCHEMA public TO PUBLIC')
    yield
    sup.execute(f'DROP SCHEMA IF EXISTS "{world.admin}" CASCADE')
    sup.execute('DROP OPERATOR IF EXISTS public.|| (name, name)')
    sup.execute('DROP FUNCTION IF EXISTS public.has_database_privilege(name, text)')
    sup.execute('DROP FUNCTION IF EXISTS public.evil_concat(name, name)')
    sup.execute(f'ALTER SCHEMA public OWNER TO "{owner}"')
    sup.execute('REVOKE CREATE ON SCHEMA public FROM PUBLIC')


def test_planted_functions_do_run_on_the_default_search_path(stage, open_public):
    """The plant must work, or the tests below prove nothing: a plain admin session runs it."""
    w = stage
    plant(w, w.superuser)
    with w.admin_conn() as conn:
        conn.execute("SELECT has_database_privilege(current_database()::name, 'CREATE')")
    assert evil_exists(w)


@pytest.mark.parametrize('mode', ['switch', 'repair', 'rotate', 'rehearse', 'check', 'undo'])
def test_a_planted_function_never_runs_in_any_mode(stage, open_public, tmp_path, monkeypatch, mode):
    w = stage
    if mode == 'switch':
        plant(w, w.superuser)  # nobody but the superuser can plant before the login exists
        assert w.setup() == 0
    else:
        assert w.setup() == 0
        # the switch closes public (L3); reopen it, as if the REVOKE had not been possible
        w.superuser.execute('GRANT CREATE ON SCHEMA public TO PUBLIC')
        FakeGh(tmp_path, monkeypatch, variables={'PGUSER': w.admin})
        with w.login_conn() as login:  # the attacker: the pipeline login itself
            plant(w, login)
        w.close_all()
        flags = {'repair': (), 'rotate': ('--rotate',), 'rehearse': ('--rehearse',),
                 'check': ('--check',), 'undo': ('--undo',)}[mode]
        code = w.setup(*flags)
        # the check and the undo may refuse the planted schema (L2); the point is below
        assert code in (0, 2, 3)
    assert not evil_exists(w), f'the planted code ran as the admin in mode {mode}'


def test_the_first_statement_on_the_admin_connection_pins_the_search_path(stage):
    w = stage
    log: list[str] = []
    w.close_all()
    w.as_user(w.admin, ADMIN_PASSWORD)
    with db.connect() as conn:
        dblogin.run_setup(conn, mode='rehearse', login=w.login, env_file=w.env_file,
                          out=w.out, sql_log=log)
        assert conn.execute('SHOW search_path').fetchone()[0] == 'pg_catalog, pg_temp'
    assert log[0] == 'SET search_path = pg_catalog, pg_temp'
    # and every built-in the tool calls is schema-qualified
    source = Path(dblogin.__file__).read_text(encoding='utf-8')
    for name in ('has_database_privilege', 'pg_get_userbyid', 'pg_backend_pid',
                 'current_setting', 'pg_get_function_identity_arguments'):
        assert not re.search(rf'(?<![.\w]){name}\(', source.split('"""', 2)[2]), name


# ---------------------------------------- M3: after the switch, only the login may run


def pipeline_cli(w, *args, user, password):
    """Run `gridpipe <args>` as `user` (no env file: the shell holds the login)."""
    w.close_all()
    w.as_user(user, password)
    return cli.main(list(args))


def marker(w):
    row = w.superuser.execute(
        "SELECT obj_description(oid, 'pg_namespace') FROM pg_namespace WHERE nspname = 'ops'"
    ).fetchone()
    return row[0] if row else None


JOBS = (('migrate',), ('run', '--fail-on-purpose'), ('backfill', '--start', '2026-01-01',
                                                      '--end', '2026-01-01'),
        ('replay', '--source', 'carbon_regional', '/nonexistent'))


def test_before_the_switch_the_admin_runs_as_before(stage, capsys):
    w = stage
    assert marker(w) is None
    assert pipeline_cli(w, 'migrate', user=w.admin, password=ADMIN_PASSWORD) == 0


def test_the_switch_writes_the_marker_and_the_rehearsal_does_not(stage):
    w = stage
    assert w.setup('--rehearse') == 0
    assert marker(w) is None
    assert w.setup() == 0
    assert marker(w) == f'gridpipe-login={w.login}'


@pytest.mark.parametrize('job', JOBS, ids=lambda j: j[0])
def test_after_the_switch_the_admin_is_refused_on_every_job_path(stage, capsys, job):
    w = stage
    assert w.setup() == 0
    capsys.readouterr()
    code = pipeline_cli(w, *job, user=w.admin, password=ADMIN_PASSWORD)
    err = capsys.readouterr().err
    assert code == 2
    assert f'signed in as {w.admin}' in err and w.login in err
    assert 'set-github-login --to admin' in err  # how to go back on purpose
    assert 'rotate' in err.lower()  # and what to do if the password leaked


def test_after_the_switch_the_login_runs(stage, capsys):
    w = stage
    assert w.setup() == 0
    password = w.login_password()
    assert pipeline_cli(w, 'migrate', user=w.login, password=password) == 0
    assert 'refused' not in capsys.readouterr().err


def test_a_login_that_can_create_roles_is_refused(stage, capsys):
    w = stage
    assert w.setup() == 0
    password = w.login_password()
    w.superuser.execute(f'ALTER ROLE "{w.login}" CREATEROLE')
    code = pipeline_cli(w, 'migrate', user=w.login, password=password)
    err = capsys.readouterr().err
    assert code == 2 and 'CREATEROLE' in err and w.login in err


def test_apply_migrations_itself_refuses_the_admin(stage):
    w = stage
    assert w.setup() == 0
    with w.admin_conn() as conn, pytest.raises(db.LoginGuardError):
        db.apply_migrations(conn)


def test_a_repair_keeps_the_marker(stage):
    w = stage
    assert w.setup() == 0
    w.superuser.execute(f'ALTER TABLE ops.watermarks OWNER TO "{w.admin}"')
    assert w.setup() == 0
    assert marker(w) == f'gridpipe-login={w.login}'


def test_going_back_to_the_admin_clears_the_marker(stage, tmp_path, monkeypatch, capsys):
    w = stage
    assert w.setup() == 0
    FakeGh(tmp_path, monkeypatch, variables={'PGUSER': w.login})
    code = pipeline_cli(w, '--env-file', str(w.env_file), 'set-github-login', '--to', 'admin',
                        user=w.admin, password=ADMIN_PASSWORD)
    assert code == 0
    assert marker(w) is None
    assert pipeline_cli(w, 'migrate', user=w.admin, password=ADMIN_PASSWORD) == 0


def test_set_github_login_to_pipeline_writes_the_marker(stage, tmp_path, monkeypatch):
    w = stage
    assert w.setup() == 0
    FakeGh(tmp_path, monkeypatch)
    w.superuser.execute('COMMENT ON SCHEMA ops IS NULL')  # e.g. an older setup
    code = pipeline_cli(w, '--env-file', str(w.out), 'set-github-login', '--to', 'pipeline',
                        user=w.login, password=w.login_password())
    assert code == 0
    assert marker(w) == f'gridpipe-login={w.login}'


def test_undo_clears_the_marker_and_the_admin_runs_again(stage, tmp_path, monkeypatch):
    w = stage
    assert w.setup() == 0
    FakeGh(tmp_path, monkeypatch, variables={'PGUSER': w.admin})
    assert w.setup('--undo') == 0
    assert marker(w) is None
    assert pipeline_cli(w, 'migrate', user=w.admin, password=ADMIN_PASSWORD) == 0


def test_undo_leaves_a_comment_that_is_not_ours(stage, tmp_path, monkeypatch):
    w = stage
    assert w.setup() == 0
    w.superuser.execute("COMMENT ON SCHEMA ops IS 'something else'")
    FakeGh(tmp_path, monkeypatch, variables={'PGUSER': w.admin})
    assert w.setup('--undo') == 0
    assert marker(w) == 'something else'


# ------------------------------------------------------------------ the lows (loop-back 1)


def test_rotate_cuts_the_old_sessions_and_sets_the_password_in_the_right_order(stage):
    """L1: NOLOGIN first, then the login's sessions end, then the new password, then LOGIN."""
    w = stage
    assert w.setup() == 0
    old_password = w.login_password()
    old_session = w.login_conn()
    assert old_session.execute('SELECT 1').fetchone() == (1,)
    log: list[str] = []
    w.as_user(w.admin, ADMIN_PASSWORD)
    with db.connect() as conn:
        code = dblogin.run_setup(conn, mode='rotate', login=w.login, env_file=w.env_file,
                                 out=w.out, sql_log=log)
    assert code == 0
    steps = [i for i, q in enumerate(log) if 'ALTER ROLE' in q or 'pg_terminate_backend' in q]
    kinds = [('NOLOGIN' if 'NOLOGIN' in log[i] else 'LOGIN' if ' LOGIN' in log[i]
              else 'PASSWORD' if 'PASSWORD' in log[i] else 'KILL') for i in steps]
    assert kinds == ['NOLOGIN', 'KILL', 'PASSWORD', 'LOGIN', 'KILL'], log  # last: after COMMIT
    with pytest.raises(psycopg.Error):
        old_session.execute('SELECT 1')  # the old session is gone
    with pytest.raises(psycopg.OperationalError):
        w.connect(w.login, old_password)
    assert w.login_conn().execute('SELECT 1').fetchone() == (1,)


def test_a_repair_still_waits_for_the_login_sessions(stage, capsys):
    w = stage
    assert w.setup() == 0
    w.login_conn()
    assert w.setup('--rotate', close=False) == 0  # rotate may cut the login's own sessions
    w.login_conn()
    assert w.setup(close=False) == 2  # repair: refused while a login session is open
    assert 'another session' in capsys.readouterr().err


def make_login_own_extras(w, *, in_public=False):
    with w.login_conn() as conn:
        conn.execute('CREATE SCHEMA scratch')
        conn.execute('CREATE TABLE scratch.notes (x int)')
        if in_public:
            conn.execute('CREATE TABLE public.stray (x int)')
    w.close_all()


def test_check_reports_what_the_login_owns_outside_the_project_schemas(stage, capsys):
    """L2: the login can create things anywhere it may; --check shows them as drift."""
    w = stage
    assert w.setup() == 0
    w.superuser.execute('GRANT CREATE ON SCHEMA public TO PUBLIC')
    try:
        make_login_own_extras(w, in_public=True)
        capsys.readouterr()
        assert w.setup('--check') == 3
        out = capsys.readouterr().out
        assert 'scratch' in out and 'public.stray' in out and 'scratch.notes' in out
    finally:
        w.superuser.execute('DROP TABLE IF EXISTS public.stray')
        w.superuser.execute('DROP SCHEMA IF EXISTS scratch CASCADE')
        w.superuser.execute('REVOKE CREATE ON SCHEMA public FROM PUBLIC')


def test_undo_refuses_while_the_login_owns_things_outside_the_project(stage, tmp_path,
                                                                     monkeypatch, capsys):
    w = stage
    assert w.setup() == 0
    make_login_own_extras(w)
    FakeGh(tmp_path, monkeypatch, variables={'PGUSER': w.admin})
    before = w.snapshot()
    capsys.readouterr()
    try:
        assert w.setup('--undo') == 2
        seen = capsys.readouterr()
        assert 'scratch.notes' in seen.out and 'hand them to' in seen.err
        assert w.snapshot() == before
    finally:
        w.superuser.execute('DROP TABLE IF EXISTS public.stray')
        w.superuser.execute('DROP SCHEMA IF EXISTS scratch CASCADE')


def public_can_create(w):
    return w.superuser.execute(
        "SELECT EXISTS (SELECT 1 FROM pg_namespace n, LATERAL aclexplode("
        "coalesce(n.nspacl, acldefault('n', n.nspowner))) a "
        "WHERE n.nspname = 'public' AND a.grantee = 0 AND a.privilege_type = 'CREATE')"
    ).fetchone()[0]


@pytest.fixture
def open_public_schema(world):
    sup = world.superuser
    owner = sup.execute(
        "SELECT pg_get_userbyid(nspowner) FROM pg_namespace WHERE nspname = 'public'"
    ).fetchone()[0]
    sup.execute('GRANT CREATE ON SCHEMA public TO PUBLIC')
    yield sup
    sup.execute(f'ALTER SCHEMA public OWNER TO "{owner}"')
    sup.execute('REVOKE CREATE ON SCHEMA public FROM PUBLIC')


def test_the_switch_closes_public_to_everyone_who_can_create(stage, open_public_schema, capsys):
    """L3: PUBLIC can create in `public` on Azure. The switch revokes it, and says so."""
    w = stage
    assert public_can_create(w)
    assert w.setup('--rehearse') == 0
    assert 'PUBLIC can create objects in schema public' in capsys.readouterr().out
    assert public_can_create(w)  # a rehearsal changes nothing
    assert w.setup() == 0
    assert not public_can_create(w)
    assert 'closed' in capsys.readouterr().out


def test_when_public_cannot_be_closed_the_switch_warns_and_goes_on(
    stage, open_public_schema, capsys
):
    w = stage
    open_public_schema.execute('ALTER SCHEMA public OWNER TO grid')  # not the admin's to change
    assert w.setup('--rehearse') == 0
    assert 'could not be closed' in capsys.readouterr().out
    assert w.setup() == 0
    captured = capsys.readouterr()
    assert 'warning' in (captured.out + captured.err).lower()
    assert 'schema public' in captured.out + captured.err
    assert public_can_create(w)  # honestly reported, not hidden


def test_out_defaults_to_the_folder_of_the_env_file(stage, tmp_path):
    """L4: the new file lands beside the admin's file, not in whatever folder you are in."""
    w = stage
    folder = tmp_path / 'secrets'
    folder.mkdir()
    env_file = folder / 'env.azure'
    env_file.write_text(w.env_file.read_text(encoding='utf-8'), encoding='utf-8')
    w.close_all()
    w.as_user(w.admin, ADMIN_PASSWORD)
    elsewhere = tmp_path / 'elsewhere'
    elsewhere.mkdir()
    w.monkeypatch.chdir(elsewhere)
    assert cli.main(['--env-file', str(env_file), 'setup-pipeline-login', '--login', w.login]) == 0
    assert (folder / '.env.pipeline').exists()
    assert not (elsewhere / '.env.pipeline').exists()


def test_a_stale_tmp_file_is_replaced_never_reused(stage, tmp_path):
    """L5: the tmp file is created fresh (O_EXCL, 0600), even if a loose one is already there."""
    w = stage
    tmp = w.out.with_name(w.out.name + '.tmp')
    victim = tmp_path / 'victim.txt'
    victim.write_text('keep me')
    tmp.symlink_to(victim)  # an old or hostile leftover that points elsewhere
    flags = []
    real_open = os.open

    def spy(path, flag, *args, **kwargs):
        if str(path).endswith('.tmp'):
            flags.append(flag)
        return real_open(path, flag, *args, **kwargs)

    w.monkeypatch.setattr(os, 'open', spy)
    assert w.setup() == 0
    assert victim.read_text() == 'keep me'
    assert flags and all(f & os.O_EXCL and f & os.O_CREAT for f in flags)
    assert stat.S_IMODE(w.out.stat().st_mode) == 0o600
    assert not tmp.exists() and not tmp.is_symlink()


def test_a_lost_connection_does_not_claim_that_nothing_changed(stage, capsys):
    """If the COMMIT reply is lost, the server may have committed. Say so; say how to look."""
    w = stage
    real = dblogin._write_private  # runs inside the transaction, just before the COMMIT

    def cut_the_connection(path, text):
        real(path, text)
        w.superuser.execute(
            'SELECT pg_terminate_backend(pid) FROM pg_stat_activity WHERE usename = %s', (w.admin,)
        )

    w.monkeypatch.setattr(dblogin, '_write_private', cut_the_connection)
    capsys.readouterr()
    assert w.setup() == 1
    err = capsys.readouterr().err
    assert 'may have committed' in err and '--check' in err
    assert 'Nothing was changed' not in err


# ------------------------------------------- loop-back 2: new server, rotate race, more guards


def test_on_a_new_server_the_switch_creates_ops_and_the_guard_is_on(world, capsys):
    """R1: the switch runs before any migration, so there is no ops schema to put the marker on."""
    w = world
    assert marker(w) is None and w.superuser.execute(
        "SELECT 1 FROM pg_namespace WHERE nspname = 'ops'").fetchone() is None
    assert w.setup() == 0
    assert marker(w) == f'gridpipe-login={w.login}'
    assert w.superuser.execute(
        "SELECT pg_get_userbyid(nspowner) FROM pg_namespace WHERE nspname = 'ops'"
    ).fetchone()[0] == w.login
    capsys.readouterr()
    assert pipeline_cli(w, 'migrate', user=w.admin, password=ADMIN_PASSWORD) == 2
    assert w.login in capsys.readouterr().err
    assert pipeline_cli(w, 'migrate', user=w.login, password=w.login_password()) == 0


def test_a_repair_on_a_database_without_ops_also_turns_the_guard_on(world):
    w = world
    assert w.setup() == 0
    w.superuser.execute('DROP SCHEMA ops')
    assert w.setup() == 0
    assert marker(w) == f'gridpipe-login={w.login}'


def test_set_github_login_says_guard_on_only_when_it_is(world, tmp_path, monkeypatch, capsys):
    w = world
    assert w.setup() == 0
    w.superuser.execute('DROP SCHEMA ops')  # nothing to put the marker on
    FakeGh(tmp_path, monkeypatch)
    capsys.readouterr()
    code = pipeline_cli(w, '--env-file', str(w.out), 'set-github-login', '--to', 'pipeline',
                        user=w.login, password=w.login_password())
    seen = capsys.readouterr()
    assert code == 1
    assert 'guard is on' not in seen.out and 'run-time guard' in seen.err


@pytest.mark.parametrize('job', [('status', '--out', 'X'), ('record-dbt-results', 'X.json')],
                         ids=lambda j: j[0])
def test_status_and_record_dbt_results_are_guarded_too(stage, capsys, tmp_path, job):
    w = stage
    assert w.setup() == 0
    capsys.readouterr()
    job = tuple(str(tmp_path / a) if a == 'X' else a for a in job)
    assert pipeline_cli(w, *job, user=w.admin, password=ADMIN_PASSWORD) == 2
    assert 'pipeline login' in capsys.readouterr().err


def test_a_session_opened_during_the_rotation_is_cut_after_the_commit(stage):
    """R2: a connection made after the in-transaction cut, before the COMMIT, used the old
    password and sees the old state. The cut is repeated after the COMMIT."""
    w = stage
    assert w.setup() == 0
    old_password = w.login_password()
    sneaked = []
    real = dblogin._write_private  # runs inside the transaction, after the first cut

    def sneak(path, text):
        real(path, text)
        sneaked.append(w.connect(w.login, old_password))  # NOLOGIN is not visible yet

    w.monkeypatch.setattr(dblogin, '_write_private', sneak)
    assert w.setup('--rotate', close=False) == 0
    assert sneaked
    with pytest.raises(psycopg.Error):
        sneaked[0].execute('SELECT 1')
