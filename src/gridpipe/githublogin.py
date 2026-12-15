"""`gridpipe set-github-login`: give GitHub the pipeline login (or the admin back).

Sets the existing variable PGUSER and the existing secret PGPASSWORD, so the
workflow files do not change. The values come from the env file and only from
it: the shell is never read, because a shell that still holds the other login
would silently set the wrong one.

The owner runs it with the workflow disabled. It makes two GitHub calls, and a
run between them would see a mixed pair.
"""
from __future__ import annotations

import sys
from pathlib import Path

import psycopg

from gridpipe import db, ghcli
from gridpipe.config import read_env_file

WORKFLOW_FILE = 'pipeline.yml'
REQUIRED = ('PGHOST', 'PGUSER', 'PGPASSWORD', 'PGDATABASE')


def _fail(message: str, code: int = 2) -> int:
    print(f'error: {message}', file=sys.stderr)
    return code


def _connect(values: dict[str, str]) -> psycopg.Connection:
    """Sign in with the file's values only. The search path is pinned (H1)."""
    return psycopg.connect(
        host=values['PGHOST'],
        port=values.get('PGPORT') or '5432',
        dbname=values['PGDATABASE'],
        user=values['PGUSER'],
        password=values['PGPASSWORD'],
        sslmode=values.get('PGSSLMODE') or 'prefer',
        connect_timeout=15,
        options='-c search_path=pg_catalog,pg_temp',  # no planted look-alikes
    )


def _update_marker(values: dict[str, str], to: str, signed_in: str) -> str | None:
    """Write (to pipeline) or clear (to admin) the run-time guard, then read it back.

    Returns an error text, or None when the marker is what it should be.
    """
    try:
        with _connect(values) as conn:
            if to == 'pipeline':
                if not db.set_login_marker(conn, signed_in):
                    return 'there is no ops schema; run setup-pipeline-login first'
                wanted = signed_in
            else:
                db.clear_login_marker(conn)
                wanted = None
            if db.read_login_marker(conn) != wanted:
                return 'the marker read back is not what was written'
    except psycopg.Error as exc:
        return type(exc).__name__ + ': ' + (str(exc).strip().splitlines() or [''])[0]
    return None


def set_github_login(env_file: Path, *, to: str, repo: str) -> int:
    values = read_env_file(env_file)
    missing = [key for key in REQUIRED if not values.get(key)]
    if missing:
        return _fail(f'{env_file} has no {", ".join(missing)}.')
    user, password = values['PGUSER'], values['PGPASSWORD']

    # 1. Prove the login works, with the file's values only (nothing from the shell).
    try:
        with _connect(values) as conn:
            signed_in, can_create_roles = conn.execute(
                'SELECT current_user, (SELECT rolcreaterole OR rolsuper FROM pg_roles '
                'WHERE rolname = current_user)'
            ).fetchone()
    except psycopg.Error as exc:  # the type only: the message can name the server
        return _fail(f'could not sign in as {user} with the settings in {env_file} '
                     f'({type(exc).__name__}). Nothing was sent to GitHub.')

    # 2. The file must hold the login the owner asked for.
    if to == 'pipeline' and can_create_roles:
        return _fail(f'{signed_in} can create roles, so it is an admin, not the pipeline login. '
                     'Use the pipeline file (.env.pipeline), or --to admin.')
    if to == 'admin' and not can_create_roles:
        return _fail(f'{signed_in} cannot create roles, so it is not the admin. '
                     'Use the admin file (.env.azure), or --to pipeline.')
    print(f'Signed in as {signed_in}.')
    print(f'GitHub PGUSER will be: {signed_in}')

    # 3. Only with the workflow disabled: no run may start between the two calls.
    try:
        state = ghcli.run_gh(
            'api', f'repos/{repo}/actions/workflows/{WORKFLOW_FILE}', '--jq', '.state'
        )
    except ghcli.GhUnavailable as exc:
        return _fail(f'cannot ask GitHub about the workflow ({exc}). Nothing was changed.')
    if state != 'disabled_manually':
        return _fail(
            f'the workflow {WORKFLOW_FILE} is not disabled (state: {state}). Disable it first: '
            f'gh workflow disable {WORKFLOW_FILE} --repo {repo}. Nothing was changed.'
        )

    # 4. The variable, then the secret (stdin: the exact bytes, never the command line).
    try:
        ghcli.run_gh('variable', 'set', 'PGUSER', '--repo', repo, '--body', signed_in)
        ghcli.run_gh('secret', 'set', 'PGPASSWORD', '--repo', repo, stdin=password.encode('utf-8'))
        read_back = ghcli.get_variable(repo, 'PGUSER')
    except ghcli.GhUnavailable as exc:
        return _fail(
            f'{exc}. GitHub may now hold a mixed pair (one value new, one old). Keep the workflow '
            'disabled and run this command again.', 1)
    if read_back != signed_in:
        return _fail(f'GitHub says PGUSER is {read_back!r}, not {signed_in!r}. Keep the workflow '
                     'disabled and run this command again.', 1)
    print(f'GitHub now has PGUSER={read_back} and a new PGPASSWORD secret.')

    # 5. The run-time guard follows GitHub: set for the pipeline login, cleared for the admin.
    problem = _update_marker(values, to, signed_in)
    if problem:
        return _fail(
            f'GitHub is set, but the run-time guard could not be updated ({problem}). Keep the '
            'workflow disabled and run this command again.', 1)
    print('The run-time guard is ' + ('on' if to == 'pipeline' else 'off')
          + '. Enable the workflow when you are ready.')
    return 0
