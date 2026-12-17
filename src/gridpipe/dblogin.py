"""`gridpipe setup-pipeline-login`: the pipeline's own, non-admin database login.

Run as the database admin. The login owns the project schemas and everything
in them, can connect, create schemas and use temporary tables in this database,
and nothing else: it cannot create roles or databases, and it is in no admin
role. GitHub then holds this login, never the admin password.

Modes (one at a time):
    (default)   create the login, or repair it if it exists (keeps its password)
    --rehearse  do everything, test it as the login, then ROLLBACK
    --check     read only: the facts, and objects the login does not own (drift)
    --rotate    a new password, then repair
    --undo      give everything back to the admin and drop the login

Why it is built this way, and what each part is for: docs/decisions/0009.
"""
from __future__ import annotations

import os
import secrets
import sys
from pathlib import Path

import psycopg
from psycopg import sql

from gridpipe import db, ghcli

DEFAULT_LOGIN = 'gridpipe'
# Every schema the pipeline or dbt creates. The login owns all that are present.
PROJECT_SCHEMAS = ('ops', 'bronze', 'silver', 'intermediate', 'gold', 'dq_failures', 'analytics')
# A lock wait becomes an error (and a rollback) instead of a hung terminal.
LOCK_TIMEOUT = '10s'
CONNECTION_LIMIT = 20
# CREATE is needed by `CREATE SCHEMA IF NOT EXISTS ops`, which every run starts with:
# PostgreSQL checks the database CREATE right before it checks that the schema exists.
GRANT_DATABASE = 'CONNECT, CREATE, TEMPORARY'
# What the login does in the rehearsal, as itself, before everything is rolled back.
SMOKE_SQL = (
    'CREATE SCHEMA IF NOT EXISTS ops',
    'CREATE TEMP TABLE smoke_temp (a integer)',
    'CREATE TABLE ops.smoke_table (a integer)',
    'ALTER TABLE ops.smoke_table ADD COLUMN b integer',
    'CREATE OR REPLACE VIEW ops.smoke_view AS SELECT a FROM ops.smoke_table',
    'ALTER TABLE ops.smoke_table RENAME TO smoke_table2',
    'ALTER TABLE ops.smoke_table2 RENAME TO smoke_table',
    'TRUNCATE ops.smoke_table',
    'DROP VIEW ops.smoke_view',
)

# relkind -> how the owner of that kind of relation is changed
_ALTER_RELATION = {
    'r': 'ALTER TABLE', 'p': 'ALTER TABLE', 'v': 'ALTER VIEW',
    'm': 'ALTER MATERIALIZED VIEW', 'f': 'ALTER FOREIGN TABLE', 'c': 'ALTER TYPE',
}
_SEQUENCE_KIND = 'S'
_SCRAM = b'scram-sha-256'

PIN_SEARCH_PATH = 'SET search_path = pg_catalog, pg_temp'
_TERMINATE_LOGIN = (
    'SELECT pg_catalog.pg_terminate_backend(pid) FROM pg_catalog.pg_stat_activity '
    'WHERE usename = %s AND pid <> pg_catalog.pg_backend_pid()'
)
MODES = ('switch', 'rehearse', 'check', 'rotate', 'undo')


class SetupError(Exception):
    """Something the owner has to read. The transaction is rolled back."""


def _say(text: str = '') -> None:
    print(text)


def _refuse(reasons: list[str]) -> int:
    for reason in reasons:
        print(f'refused: {reason}', file=sys.stderr)
    return 2


def _execute(conn, query, params=None, log: list[str] | None = None):
    if log is not None:
        log.append(query.as_string(conn) if isinstance(query, sql.Composable) else str(query))
    return conn.execute(query, params)


# ------------------------------------------------------------------ the facts


def _whoami(conn) -> tuple[str, str, bool]:
    user, database, can_create = conn.execute(
        'SELECT current_user, pg_catalog.current_database(), '
        '(SELECT rolcreaterole OR rolsuper FROM pg_roles WHERE rolname = current_user)'
    ).fetchone()
    return user, database, bool(can_create)


def _role_exists(conn, name: str) -> bool:
    return conn.execute('SELECT 1 FROM pg_roles WHERE rolname = %s', (name,)).fetchone() is not None


def _other_sessions(
    conn, admin: str, login: str, *, with_login: bool = True
) -> list[tuple[str, str, str]]:
    """Other sessions of the admin or the login in this database.

    Filtered on the two names the pipeline uses: the other columns of
    pg_stat_activity are hidden for roles the admin has no rights over.
    """
    return conn.execute(
        'SELECT usename, application_name, coalesce(state, \'?\') FROM pg_stat_activity '
        'WHERE datname = pg_catalog.current_database() '
        'AND pid <> pg_catalog.pg_backend_pid() AND usename IN (%s, %s) '
        'ORDER BY usename, pid',
        (admin, login if with_login else admin),
    ).fetchall()


def _not_owned(conn, login: str) -> list[tuple[str, str, str]]:
    """(kind, name, owner) of everything in the project schemas that `login` does not own."""
    return conn.execute(
        """
        SELECT 'schema', nspname, pg_catalog.pg_get_userbyid(nspowner) FROM pg_namespace
          WHERE nspname = ANY(%(s)s) AND pg_catalog.pg_get_userbyid(nspowner) <> %(l)s
        UNION ALL
        SELECT CASE c.relkind WHEN 'S' THEN 'sequence' WHEN 'v' THEN 'view'
                   WHEN 'm' THEN 'materialized view' WHEN 'c' THEN 'type' ELSE 'table' END,
               pg_catalog.concat(n.nspname, '.', c.relname), pg_catalog.pg_get_userbyid(c.relowner)
          FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace
          WHERE n.nspname = ANY(%(s)s) AND c.relkind IN ('r','p','v','m','f','S','c')
            AND pg_catalog.pg_get_userbyid(c.relowner) <> %(l)s
        UNION ALL
        SELECT 'function', pg_catalog.concat(n.nspname, '.', p.proname, '(',
               pg_catalog.pg_get_function_identity_arguments(p.oid), ')'),
               pg_catalog.pg_get_userbyid(p.proowner)
          FROM pg_proc p JOIN pg_namespace n ON n.oid = p.pronamespace
          WHERE n.nspname = ANY(%(s)s) AND pg_catalog.pg_get_userbyid(p.proowner) <> %(l)s
        UNION ALL
        SELECT 'type', pg_catalog.concat(n.nspname, '.', t.typname),
               pg_catalog.pg_get_userbyid(t.typowner)
          FROM pg_type t JOIN pg_namespace n ON n.oid = t.typnamespace
          WHERE n.nspname = ANY(%(s)s) AND t.typtype IN ('e','d','r')
            AND pg_catalog.pg_get_userbyid(t.typowner) <> %(l)s
        ORDER BY 1, 2
        """,
        {'s': list(PROJECT_SCHEMAS), 'l': login},
    ).fetchall()


def _moves(conn, login: str) -> list[str]:
    """The ALTER ... OWNER statements, in the order that works.

    Schemas first. Then tables, views and the like (their indexes and owned
    sequences follow them: a sequence that belongs to a table cannot be moved
    alone, and its OID is lower than its table's, so an OID order breaks).
    Then standalone sequences, routines and types.
    """
    owner = sql.Identifier(login)
    statements: list[sql.Composable] = []
    for (schema,) in conn.execute(
        'SELECT nspname FROM pg_namespace WHERE nspname = ANY(%s) '
        'AND pg_catalog.pg_get_userbyid(nspowner) <> %s ORDER BY nspname',
        (list(PROJECT_SCHEMAS), login),
    ):
        statements.append(
            sql.SQL('ALTER SCHEMA {} OWNER TO {}').format(sql.Identifier(schema), owner)
        )
    for schema, name, kind in conn.execute(
        """
        SELECT n.nspname, c.relname, c.relkind FROM pg_class c
          JOIN pg_namespace n ON n.oid = c.relnamespace
          WHERE n.nspname = ANY(%s) AND c.relkind = ANY(%s)
            AND pg_catalog.pg_get_userbyid(c.relowner) <> %s
          ORDER BY n.nspname, c.relname
        """,
        (list(PROJECT_SCHEMAS), list(_ALTER_RELATION), login),
    ):
        statements.append(
            sql.SQL('{} {}.{} OWNER TO {}').format(
                sql.SQL(_ALTER_RELATION[kind]), sql.Identifier(schema), sql.Identifier(name), owner
            )
        )
    for schema, name in conn.execute(
        """
        SELECT n.nspname, c.relname FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace
          WHERE n.nspname = ANY(%s) AND c.relkind = %s
            AND pg_catalog.pg_get_userbyid(c.relowner) <> %s
            AND NOT EXISTS (SELECT 1 FROM pg_depend d WHERE d.classid = 'pg_class'::regclass
                            AND d.objid = c.oid AND d.deptype IN ('a', 'i'))
          ORDER BY n.nspname, c.relname
        """,
        (list(PROJECT_SCHEMAS), _SEQUENCE_KIND, login),
    ):
        statements.append(
            sql.SQL('ALTER SEQUENCE {}.{} OWNER TO {}').format(
                sql.Identifier(schema), sql.Identifier(name), owner
            )
        )
    for schema, name, args in conn.execute(
        """
        SELECT n.nspname, p.proname,
               pg_catalog.pg_get_function_identity_arguments(p.oid) FROM pg_proc p
          JOIN pg_namespace n ON n.oid = p.pronamespace
          WHERE n.nspname = ANY(%s) AND pg_catalog.pg_get_userbyid(p.proowner) <> %s
          ORDER BY n.nspname, p.proname, 3
        """,
        (list(PROJECT_SCHEMAS), login),
    ):
        # `args` comes from the catalog (type names), not from a user.
        statements.append(
            sql.SQL('ALTER ROUTINE {}.{}({}) OWNER TO {}').format(
                sql.Identifier(schema), sql.Identifier(name), sql.SQL(args), owner
            )
        )
    for schema, name in conn.execute(
        """
        SELECT n.nspname, t.typname FROM pg_type t JOIN pg_namespace n ON n.oid = t.typnamespace
          WHERE n.nspname = ANY(%s) AND t.typtype IN ('e','d','r')
            AND pg_catalog.pg_get_userbyid(t.typowner) <> %s
          ORDER BY n.nspname, t.typname
        """,
        (list(PROJECT_SCHEMAS), login),
    ):
        statements.append(
            sql.SQL('ALTER TYPE {}.{} OWNER TO {}').format(
                sql.Identifier(schema), sql.Identifier(name), owner
            )
        )
    return [statement.as_string(conn) for statement in statements]


def _owned_elsewhere(conn, login: str) -> list[tuple[str, str, str]]:
    """(kind, name, owner) of what `login` owns outside the project schemas (L2).

    The pipeline never creates these. A login that does has been misused, and `--undo` would
    hand them to the admin, who would then own (and run) them.
    """
    return conn.execute(
        """
        SELECT 'schema', n.nspname, %(l)s FROM pg_catalog.pg_namespace n
          WHERE n.nspowner = %(l)s::regrole AND n.nspname <> ALL(%(s)s)
            AND n.nspname !~ '^pg_' AND n.nspname <> 'information_schema'
        UNION ALL
        SELECT CASE c.relkind WHEN 'v' THEN 'view' WHEN 'm' THEN 'materialized view'
                              WHEN 'S' THEN 'sequence' ELSE 'table' END,
               pg_catalog.concat(n.nspname, '.', c.relname), %(l)s
          FROM pg_catalog.pg_class c JOIN pg_catalog.pg_namespace n ON n.oid = c.relnamespace
          WHERE c.relowner = %(l)s::regrole AND n.nspname <> ALL(%(s)s)
            AND n.nspname !~ '^pg_' AND n.nspname <> 'information_schema'
            AND c.relkind IN ('r', 'p', 'v', 'm', 'f', 'S')
            AND NOT EXISTS (SELECT 1 FROM pg_catalog.pg_depend d
                            WHERE d.classid = 'pg_catalog.pg_class'::regclass
                              AND d.objid = c.oid AND d.deptype IN ('a', 'i'))
        UNION ALL
        SELECT 'function', pg_catalog.concat(n.nspname, '.', p.proname, '(',
               pg_catalog.pg_get_function_identity_arguments(p.oid), ')'), %(l)s
          FROM pg_catalog.pg_proc p JOIN pg_catalog.pg_namespace n ON n.oid = p.pronamespace
          WHERE p.proowner = %(l)s::regrole AND n.nspname <> ALL(%(s)s)
            AND n.nspname !~ '^pg_' AND n.nspname <> 'information_schema'
        UNION ALL
        SELECT 'type', pg_catalog.concat(n.nspname, '.', t.typname), %(l)s
          FROM pg_catalog.pg_type t JOIN pg_catalog.pg_namespace n ON n.oid = t.typnamespace
          WHERE t.typowner = %(l)s::regrole AND n.nspname <> ALL(%(s)s)
            AND n.nspname !~ '^pg_' AND n.nspname <> 'information_schema'
            AND t.typrelid = 0 AND t.typelem = 0
        ORDER BY 1, 2
        """,
        {'l': login, 's': list(PROJECT_SCHEMAS)},
    ).fetchall()


def _public_can_create(conn) -> bool:
    """Whether PUBLIC (everyone) can create objects in schema public (the ACL, not a guess)."""
    return bool(conn.execute(
        'SELECT EXISTS (SELECT 1 FROM pg_catalog.pg_namespace n, LATERAL pg_catalog.aclexplode('
        "coalesce(n.nspacl, pg_catalog.acldefault('n', n.nspowner))) a "
        "WHERE n.nspname = 'public' AND a.grantee = 0 AND a.privilege_type = 'CREATE')"
    ).fetchone()[0])


def _close_public(conn, admin: str, log, *, rehearse: bool) -> None:
    """L3: take CREATE on schema public away from PUBLIC, so the login's reach stays small.

    A REVOKE by someone who is not the owner only gives a WARNING, so success is read from the
    ACL afterwards. The attempt runs in a savepoint: failing must not fail the switch.
    """
    if not _public_can_create(conn):
        _say('schema public: PUBLIC cannot create objects there. Nothing to close.')
        return
    try:
        with conn.transaction():
            _execute(conn, 'REVOKE CREATE ON SCHEMA public FROM PUBLIC', log=log)
    except psycopg.Error:
        pass
    if _public_can_create(conn):
        text = (f'PUBLIC can create objects in schema public, and it could not be closed by '
                f'{admin} (not the schema owner). The login could leave objects there. Close it '
                'as the owner: REVOKE CREATE ON SCHEMA public FROM PUBLIC.')
        if rehearse:
            _say(f'schema public: {text}')
        else:
            print(f'warning: {text}', file=sys.stderr)
    else:
        _say('schema public: PUBLIC can create objects in schema public now; '
             + ('the switch would close it.' if rehearse else 'closed.'))


def _report(conn, admin: str, login: str, sessions) -> list[tuple[str, str, str]]:
    """Print the facts the owner needs to see on the real server. Returns the objects not owned."""
    database = conn.execute(
        'SELECT pg_catalog.current_database(), pg_catalog.pg_get_userbyid(datdba),'
        ' pg_catalog.version()'
        ' FROM pg_database WHERE datname = pg_catalog.current_database()'
    ).fetchone()
    _say(f'database: {database[0]}')
    _say(f'database owner: {database[1]}')
    _say(f'server: {database[2].split(",")[0]}')
    _say(f'signed in as: {admin}')
    if conn.info.server_version >= 160000:
        rows = conn.execute(
            'SELECT roleid::regrole::text, admin_option, inherit_option, set_option '
            'FROM pg_auth_members WHERE member = %s::regrole ORDER BY 1',
            (admin,),
        ).fetchall()
        memberships = ', '.join(f'{r[0]} (admin={r[1]}, inherit={r[2]}, set={r[3]})' for r in rows)
    else:
        rows = conn.execute(
            'SELECT roleid::regrole::text, admin_option FROM pg_auth_members '
            'WHERE member = %s::regrole ORDER BY 1', (admin,),
        ).fetchall()
        memberships = ', '.join(f'{r[0]} (admin={r[1]})' for r in rows)
    _say(f'{admin} is a member of: {memberships or "nothing"}')
    settings = conn.execute(
        "SELECT pg_catalog.current_setting('createrole_self_grant', true), "
        "pg_catalog.current_setting('password_encryption')"
    ).fetchone()
    _say(f'createrole_self_grant: {settings[0] or "(not in this server version)"}')
    _say(f'password_encryption: {settings[1]}')
    if sessions:
        _say('other sessions: ' + '; '.join(f'{u} / {a or "-"} / {s}' for u, a, s in sessions))
    else:
        _say('other sessions: none')
    _say('schemas (owner):')
    for name, owner in conn.execute(
        "SELECT nspname, pg_catalog.pg_get_userbyid(nspowner) FROM pg_namespace "
        "WHERE nspname !~ '^pg_' AND nspname <> 'information_schema' ORDER BY nspname"
    ):
        note = '' if name in PROJECT_SCHEMAS else '  (not a project schema; never changed)'
        _say(f'  {name} (owner {owner}){note}')
    foreign = _not_owned(conn, login)
    owners: dict[str, int] = {}
    for _kind, _name, owner in foreign:
        owners[owner] = owners.get(owner, 0) + 1
    by_owner = ', '.join(f'{count} owned by {owner}' for owner, count in sorted(owners.items()))
    _say(f'objects in the project schemas not owned by {login}: {by_owner or "none"}')
    return foreign


def _list_objects(foreign, limit: int = 40) -> None:
    for kind, name, owner in foreign[:limit]:
        _say(f'  {kind}: {name} (owner {owner})')
    if len(foreign) > limit:
        _say(f'  ... and {len(foreign) - limit} more')


# ----------------------------------------------------------- the password file


def _render_env(source: Path | None, user: str, password: str) -> str:
    """The admin's env file with PGUSER and PGPASSWORD replaced. Everything else is kept."""
    lines = ['# Written by `gridpipe setup-pipeline-login`. Git-ignored. Not an admin login.']
    seen: set[str] = set()
    source_lines = source.read_text(encoding='utf-8').splitlines() if source else []
    for raw in source_lines:
        stripped = raw.strip()
        if not stripped or stripped.startswith('#') or '=' not in stripped:
            continue
        key = stripped.split('=', 1)[0].strip()
        if key == 'PGUSER':
            lines.append(f'PGUSER={user}')
        elif key == 'PGPASSWORD':
            lines.append(f'PGPASSWORD={password}')
        else:
            lines.append(stripped)
        seen.add(key)
    for key, value in (('PGUSER', user), ('PGPASSWORD', password)):
        if key not in seen:
            lines.append(f'{key}={value}')
    return '\n'.join(lines) + '\n'


def _write_private(path: Path, text: str) -> None:
    path.unlink(missing_ok=True)  # a stale or hostile leftover (a link is removed, not followed)
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, 'w', encoding='utf-8', newline='\n') as handle:
        handle.write(text)
    try:
        os.chmod(path, 0o600)
    except OSError:  # Windows: the mode bits mean little there
        pass


def _publish(tmp: Path, out: Path) -> None:
    os.replace(tmp, out)


# ------------------------------------------------------------------- the modes


def _smoke_test(conn, login: str, log) -> None:
    """Do what the pipeline does, as the login, inside a savepoint that is rolled back."""
    table = conn.execute(
        "SELECT n.nspname, c.relname FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace "
        "WHERE n.nspname = ANY(%s) AND c.relkind = 'r' AND c.relowner = %s::regrole "
        "ORDER BY n.nspname, c.relname LIMIT 1",
        (list(PROJECT_SCHEMAS), login),
    ).fetchone()
    statements = list(SMOKE_SQL)
    if table:  # the rename dbt does when it rebuilds a table
        qualified = sql.SQL('{}.{}').format(sql.Identifier(table[0]), sql.Identifier(table[1]))
        statements.append(
            sql.SQL('ALTER TABLE {} RENAME TO {}').format(
                qualified, sql.Identifier(table[1] + '__smoke')).as_string(conn))
        statements.append(
            sql.SQL('ALTER TABLE {}.{} RENAME TO {}').format(
                sql.Identifier(table[0]), sql.Identifier(table[1] + '__smoke'),
                sql.Identifier(table[1])).as_string(conn))
    try:
        with conn.transaction():
            _execute(conn, sql.SQL('SET LOCAL ROLE {}').format(sql.Identifier(login)), log=log)
            for statement in statements:
                conn.execute(statement)
            conn.execute('RESET ROLE')
            raise psycopg.Rollback()
    except psycopg.Error as exc:
        raise SetupError(f'smoke test as {login} failed: {_message(exc)}') from exc


def _lock_timeout() -> sql.Composable:
    return sql.SQL('SET LOCAL lock_timeout = {}').format(sql.Literal(LOCK_TIMEOUT))


def _message(exc: Exception) -> str:
    return str(exc).strip().splitlines()[0] if str(exc).strip() else type(exc).__name__


def _preflight(conn, *, mode, admin, login, can_create, check_sessions) -> list[str]:
    reasons = []
    if admin == login:
        reasons.append(
            f'you are signed in as {login}, which is the login itself. Use the admin file.'
        )
    if not can_create:
        reasons.append(f'{admin} cannot create roles, so it is not the database admin.')
    if mode != 'undo' and not conn.execute(
        "SELECT pg_catalog.has_database_privilege("
        "pg_catalog.current_database(), 'CREATE WITH GRANT OPTION')"
    ).fetchone()[0]:
        reasons.append(
            f'{admin} has no CREATE WITH GRANT OPTION on this database, so it cannot give the '
            'login the right to create schemas.'
        )
    if check_sessions:
        # --rotate cuts the login's own sessions itself (L1), so only the admin's count there.
        sessions = _other_sessions(conn, admin, login, with_login=mode != 'rotate')
        if sessions:
            reasons.append(
                'another session is in this database (a run may be in progress). Wait or '
                'disable the workflow, then try again: '
                + '; '.join(f'{u} / {a or "-"} / {s}' for u, a, s in sessions)
            )
    return reasons


def _check(conn, admin: str, login: str) -> int:
    with conn.transaction():
        conn.execute('SET TRANSACTION READ ONLY')
        sessions = _other_sessions(conn, admin, login)
        exists = _role_exists(conn, login)
        _report(conn, admin, login, sessions)
        if not exists:
            _say(f'login {login} does not exist yet: nothing can have drifted.')
            return 0
        foreign = _not_owned(conn, login)
        extras = _owned_elsewhere(conn, login)
    if extras:
        _say(f'drift: {login} owns {len(extras)} objects outside the project schemas. The '
             'pipeline never creates these. Look at them before you decide:')
        _list_objects(extras)
    if not foreign:
        if not extras:
            _say('no drift: the login owns everything in the project schemas.')
            return 0
        return 3
    _say(f'drift: {len(foreign)} objects are not owned by {login}. The next run could fail.')
    _list_objects(foreign)
    _say('Repair (disable the workflow first): gridpipe --env-file .env.azure setup-pipeline-login')
    return 3


def _undo(conn, admin: str, login: str, log, *, repo: str, force: bool) -> int:
    if not _role_exists(conn, login):
        return _refuse([f'the login {login} does not exist.'])
    try:
        current = ghcli.get_variable(repo, 'PGUSER')
    except ghcli.GhUnavailable as exc:
        if not force:
            return _refuse([
                f'cannot ask GitHub which login the pipeline uses ({exc}). If you are sure it no '
                f'longer uses {login}, run again with --force.'
            ])
    else:
        if current == login:
            return _refuse([
                f'GitHub still signs in as {login} (the PGUSER variable). Put the admin back '
                'first: gridpipe --env-file .env.azure set-github-login --to admin'
            ])
    extras = _owned_elsewhere(conn, login)
    if extras:
        _list_objects(extras)
        return _refuse([
            f'{login} owns {len(extras)} objects outside the project schemas (listed above). '
            f'--undo would hand them to {admin}, who would then own them. Look at them first, '
            'and drop or move what is not yours.'
        ])
    moved = len(_not_owned(conn, admin))
    try:
        with conn.transaction():
            _execute(conn, _lock_timeout(), log=log)
            ident = sql.Identifier(login)
            _execute(conn, sql.SQL('REASSIGN OWNED BY {} TO CURRENT_USER').format(ident), log=log)
            _execute(conn, sql.SQL('DROP OWNED BY {}').format(ident), log=log)
            db.clear_login_marker(conn)  # the admin owns ops again; the guard must not remain
            _execute(conn, sql.SQL('DROP ROLE {}').format(ident), log=log)
    except psycopg.Error as exc:
        print(f'error: undo failed, nothing changed: {_message(exc)}', file=sys.stderr)
        return 1
    _say(f'login {login} removed. Everything it owned now belongs to {admin}. '
         f'({moved} objects were handed back.)')
    return 0


def _turn_guard_on(conn, login: str, log) -> None:
    """Write the run-time marker, and read it back. On a new server `ops` does not exist yet
    (the switch runs before the first migration), so create it, owned by the login."""
    if not conn.execute("SELECT 1 FROM pg_catalog.pg_namespace WHERE nspname = 'ops'").fetchone():
        _execute(
            conn, sql.SQL('CREATE SCHEMA ops AUTHORIZATION {}').format(sql.Identifier(login)),
            log=log,
        )
    if not db.set_login_marker(conn, login) or db.read_login_marker(conn) != login:
        raise SetupError('the run-time guard could not be written (COMMENT ON SCHEMA ops)')


def _switch(conn, admin, login, *, mode, env_file, out, log) -> int:
    rehearse = mode == 'rehearse'
    exists = _role_exists(conn, login)
    if mode == 'rotate' and not exists:
        return _refuse([f'the login {login} does not exist. Run the setup without --rotate first.'])
    new_password = (not exists) or mode == 'rotate'
    if new_password and not rehearse and env_file is None:
        return _refuse(['this needs --env-file (the admin file): the new file is written from it.'])
    password = secrets.token_urlsafe(32) if new_password else None
    tmp = out.with_name(out.name + '.tmp')
    wrote_tmp = False
    ident = sql.Identifier(login)
    try:
        with conn.transaction():
            _execute(conn, _lock_timeout(), log=log)
            if rehearse:  # the facts as they are now, before anything below changes them
                foreign = _report(conn, admin, login, _other_sessions(conn, admin, login))
                _say(f'objects that would move: {len(foreign)}')
                _list_objects(foreign)
            if not exists:
                _execute(
                    conn,
                    sql.SQL(
                        'CREATE ROLE {} LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE NOREPLICATION '
                        'NOBYPASSRLS CONNECTION LIMIT {}'
                    ).format(ident, sql.Literal(CONNECTION_LIMIT)),
                    log=log,
                )
            if mode == 'rotate':
                # L1: no session may keep the old password, or open one during the change.
                _execute(conn, sql.SQL('ALTER ROLE {} NOLOGIN').format(ident), log=log)
                _execute(conn, _TERMINATE_LOGIN, (login,), log=log)
            if password:
                # The server gets the SCRAM verifier, never the clear text.
                verifier = conn.pgconn.encrypt_password(password.encode(), login.encode(), _SCRAM)
                _execute(
                    conn,
                    sql.SQL('ALTER ROLE {} PASSWORD {}').format(
                        ident, sql.Literal(verifier.decode())
                    ),
                    log=log,
                )
            if mode == 'rotate':
                _execute(conn, sql.SQL('ALTER ROLE {} LOGIN').format(ident), log=log)
            # PostgreSQL 16: CREATEROLE alone gives ADMIN OPTION only. Handing objects over
            # needs "must be able to SET ROLE", which this membership gives.
            _execute(conn, sql.SQL('GRANT {} TO CURRENT_USER').format(ident), log=log)
            _execute(
                conn,
                sql.SQL('GRANT {} ON DATABASE {} TO {}').format(
                    sql.SQL(GRANT_DATABASE), sql.Identifier(conn.info.dbname), ident),
                log=log,
            )
            moves = _moves(conn, login)
            for statement in moves:
                _execute(conn, statement, log=log)
            remaining = _not_owned(conn, login)
            if remaining:
                _list_objects(remaining)
                raise SetupError(
                    f'verify failed: {len(remaining)} objects are not owned by {login}'
                )
            _say(f'verify: 0 objects not owned by {login} ({len(moves)} moved)')
            # M3: from now on a run that signs in as anyone else is refused
            _turn_guard_on(conn, login, log)
            _close_public(conn, admin, log, rehearse=rehearse)
            if rehearse:
                _smoke_test(conn, login, log)
                _say(f'smoke test as {login}: OK (create, alter, view, rename, truncate, temp)')
                raise psycopg.Rollback()
            if password:
                _write_private(tmp, _render_env(env_file, login, password))
                wrote_tmp = True
    except SetupError as exc:
        print(f'error: {exc}. Nothing was changed.', file=sys.stderr)
        _cleanup(tmp, wrote_tmp)
        return 1
    except psycopg.Error as exc:
        if conn.closed or conn.broken:  # the COMMIT reply may be what was lost
            print(
                f'error: the connection was lost ({_message(exc)}). It may have committed: '
                'run `setup-pipeline-login --check` to see, and `--rotate` if a new password '
                'was meant to be written.', file=sys.stderr)
        else:
            print(f'error: {_message(exc)}. Nothing was changed.', file=sys.stderr)
        _cleanup(tmp, wrote_tmp)
        return 1
    if rehearse:
        _say('rehearsal OK, rolled back. Nothing was changed.')
        return 0
    if mode == 'rotate':
        # A session opened after the cut inside the transaction, before the COMMIT, still used
        # the old password. Cut again now that the new state is visible to everyone.
        try:
            _execute(conn, _TERMINATE_LOGIN, (login,), log=log)
        except psycopg.Error as exc:
            print(f'warning: could not end the login\'s last sessions ({_message(exc)}). '
                  'Run --rotate again.', file=sys.stderr)
    if not password:
        _say(f'repair done: {login} owns everything again. Its password is unchanged.')
        return 0
    try:
        _publish(tmp, out)
    except OSError as exc:
        print(
            f'error: {login} is set up, but {out} could not be written ({_message(exc)}). '
            f'The new password is in {tmp}. If that file is lost, run again with --rotate '
            '(with the workflow disabled).',
            file=sys.stderr,
        )
        return 1
    _say(f'login {login} is ready. The new password is in {out} (nothing printed).')
    return 0


def _cleanup(tmp: Path, wrote: bool) -> None:
    if wrote:
        tmp.unlink(missing_ok=True)


def run_setup(
    conn: psycopg.Connection,
    *,
    mode: str = 'switch',
    login: str = DEFAULT_LOGIN,
    env_file: Path | None = None,
    out: Path = Path('.env.pipeline'),
    repo: str = 'skeptre/gb-grid-pipeline',
    force: bool = False,
    check_sessions: bool = True,
    sql_log: list[str] | None = None,
) -> int:
    """Run one mode. Returns the exit code: 0 ok, 1 failed, 2 refused, 3 drift (--check)."""
    if mode not in MODES:
        raise ValueError(f'unknown mode {mode!r}')
    # H1: the login can plant look-alike functions and operators in a schema named after the
    # admin or in `public`. Pin the path before anything else, so only pg_catalog is searched.
    _execute(conn, PIN_SEARCH_PATH, log=sql_log)
    if not conn.autocommit:
        conn.commit()  # session-wide: a later rollback must not undo the pin
    admin, _database, can_create = _whoami(conn)
    if mode == 'check':
        return _check(conn, admin, login)
    reasons = _preflight(
        conn, mode=mode, admin=admin, login=login, can_create=can_create,
        check_sessions=check_sessions,
    )
    if reasons:
        return _refuse(reasons)
    if mode == 'undo':
        return _undo(conn, admin, login, sql_log, repo=repo, force=force)
    return _switch(conn, admin, login, mode=mode, env_file=env_file, out=Path(out), log=sql_log)
