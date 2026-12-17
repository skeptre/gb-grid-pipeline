"""`gridpipe set-github-login`: puts the pipeline login (or the admin) into GitHub.

The real `gh` is never run: tests/fake_gh.py puts a fake first on PATH that
records the arguments and the exact bytes sent on stdin.
"""
import os
import secrets

import pytest

from gridpipe import cli
from gridpipe.config import env_conflicts, read_env_file
from gridpipe.githublogin import set_github_login
from tests.fake_gh import FakeGh, no_gh

# Made up at run time, so no password text is in the code. The login's has a space, a double
# quote and a $, which must survive the trip to gh.
LOGIN_PASSWORD = secrets.token_urlsafe(12) + ' $"' + secrets.token_urlsafe(12)
ADMIN_PASSWORD = secrets.token_urlsafe(24)
PGVARS = ('PGHOST', 'PGPORT', 'PGUSER', 'PGPASSWORD', 'PGDATABASE', 'PGSSLMODE')


@pytest.fixture
def roles(clean_db, tmp_path, monkeypatch):
    """An admin (can create roles) and a login (cannot), each with an env file."""
    database = os.environ['PGDATABASE']
    admin, login = f'{database}_gh_admin', f'{database}_gh_login'
    for name in (login, admin):
        if clean_db.execute('SELECT 1 FROM pg_roles WHERE rolname = %s', (name,)).fetchone():
            clean_db.execute(f'DROP ROLE "{name}"')
    clean_db.execute(f'CREATE ROLE "{admin}" LOGIN CREATEROLE PASSWORD \'{ADMIN_PASSWORD}\'')
    clean_db.execute(f'CREATE ROLE "{login}" LOGIN PASSWORD \'{LOGIN_PASSWORD}\'')
    # what the setup leaves behind: ops owned by the login, which the admin reaches by membership
    clean_db.execute(f'GRANT "{login}" TO "{admin}"')
    clean_db.execute(f'CREATE SCHEMA IF NOT EXISTS ops AUTHORIZATION "{login}"')

    def env_file(name, user, password):
        path = tmp_path / name
        path.write_text(
            f"PGHOST={os.environ.get('PGHOST', 'localhost')}\n"
            f"PGPORT={os.environ.get('PGPORT', '5432')}\nPGUSER={user}\nPGPASSWORD={password}\n"
            f'PGDATABASE={database}\nPGSSLMODE=prefer\n',
            encoding='utf-8',
        )
        return path

    # the shell holds no database settings unless a test puts them there
    for name in PGVARS:
        monkeypatch.delenv(name, raising=False)
    yield {
        'admin': admin, 'login': login,
        'admin_file': env_file('admin.env', admin, ADMIN_PASSWORD),
        'login_file': env_file('login.env', login, LOGIN_PASSWORD),
    }
    clean_db.execute('DROP SCHEMA IF EXISTS ops CASCADE')
    clean_db.execute(f'DROP ROLE "{login}"')
    clean_db.execute(f'DROP ROLE "{admin}"')


def gh_secret_calls(gh):
    return [c for c in gh.calls() if c['args'][:2] == ['secret', 'set']]


def test_to_pipeline_sets_the_variable_and_the_exact_password_bytes(
    roles, tmp_path, monkeypatch, capsys
):
    gh = FakeGh(tmp_path, monkeypatch)
    assert set_github_login(roles['login_file'], to='pipeline', repo='o/r') == 0
    assert gh.variable('PGUSER') == roles['login']
    assert gh.secret('PGPASSWORD') == LOGIN_PASSWORD.encode()  # no newline, no quotes added
    assert b'\n' not in gh.secret('PGPASSWORD')
    secret_call = gh_secret_calls(gh)[0]
    assert secret_call['args'] == ['secret', 'set', 'PGPASSWORD', '--repo', 'o/r']  # not --body
    assert LOGIN_PASSWORD not in ' '.join(sum((c['args'] for c in gh.calls()), []))
    out = capsys.readouterr()
    assert f"GitHub PGUSER will be: {roles['login']}" in out.out
    assert LOGIN_PASSWORD not in out.out + out.err
    # read back, and the workflow state was checked first
    assert gh.calls()[0]['args'][:2] == ['api', 'repos/o/r/actions/workflows/pipeline.yml']
    assert gh.calls()[-1]['args'] == ['variable', 'get', 'PGUSER', '--repo', 'o/r']
    assert f"GitHub now has PGUSER={roles['login']}" in out.out


def test_to_admin_puts_the_admin_back(roles, tmp_path, monkeypatch):
    gh = FakeGh(tmp_path, monkeypatch, variables={'PGUSER': roles['login']})
    assert set_github_login(roles['admin_file'], to='admin', repo='o/r') == 0
    assert gh.variable('PGUSER') == roles['admin']
    assert gh.secret('PGPASSWORD') == ADMIN_PASSWORD.encode()


@pytest.mark.parametrize(
    ('to', 'file', 'message'),
    [
        ('pipeline', 'admin_file', 'can create roles'),
        ('admin', 'login_file', 'cannot create roles'),
    ],
)
def test_the_direction_must_match_the_role_that_signed_in(
    roles, tmp_path, monkeypatch, capsys, to, file, message
):
    gh = FakeGh(tmp_path, monkeypatch)
    assert set_github_login(roles[file], to=to, repo='o/r') == 2
    assert message in capsys.readouterr().err
    assert gh.calls() == []


def test_bad_credentials_make_no_gh_call(roles, tmp_path, monkeypatch, capsys):
    gh = FakeGh(tmp_path, monkeypatch)
    bad = tmp_path / 'bad.env'
    bad.write_text(
        roles['login_file'].read_text().replace(LOGIN_PASSWORD, 'wrong'), encoding='utf-8'
    )
    assert set_github_login(bad, to='pipeline', repo='o/r') == 2
    err = capsys.readouterr().err
    assert 'could not sign in' in err and 'wrong' not in err
    assert gh.calls() == []


def test_a_file_without_the_settings_is_refused(roles, tmp_path, monkeypatch, capsys):
    gh = FakeGh(tmp_path, monkeypatch)
    short = tmp_path / 'short.env'
    short.write_text('PGUSER=x\n', encoding='utf-8')
    assert set_github_login(short, to='pipeline', repo='o/r') == 2
    assert 'PGHOST' in capsys.readouterr().err
    assert gh.calls() == []


def test_gh_missing_is_refused(roles, tmp_path, monkeypatch, capsys):
    no_gh(tmp_path, monkeypatch)
    assert set_github_login(roles['login_file'], to='pipeline', repo='o/r') == 2
    assert 'gh' in capsys.readouterr().err


def test_refused_while_the_workflow_is_enabled(roles, tmp_path, monkeypatch, capsys):
    gh = FakeGh(tmp_path, monkeypatch, workflow_state='active')
    assert set_github_login(roles['login_file'], to='pipeline', repo='o/r') == 2
    assert 'disable' in capsys.readouterr().err
    assert [c['args'][0] for c in gh.calls()] == ['api']  # looked, and touched nothing
    assert gh.variable('PGUSER') is None


def test_the_values_come_from_the_file_never_from_the_shell(roles, tmp_path, monkeypatch):
    """Case A of the review: the shell holds the admin, the file holds the login."""
    gh = FakeGh(tmp_path, monkeypatch)
    monkeypatch.setenv('PGUSER', roles['admin'])
    monkeypatch.setenv('PGPASSWORD', ADMIN_PASSWORD)
    monkeypatch.setenv('PGHOST', 'not-the-host.invalid')
    assert set_github_login(roles['login_file'], to='pipeline', repo='o/r') == 0
    assert gh.variable('PGUSER') == roles['login']
    assert gh.secret('PGPASSWORD') == LOGIN_PASSWORD.encode()


def test_a_failed_second_call_says_to_run_it_again(roles, tmp_path, monkeypatch, capsys):
    gh = FakeGh(tmp_path, monkeypatch, fail=['secret set'])
    assert set_github_login(roles['login_file'], to='pipeline', repo='o/r') == 1
    err = capsys.readouterr().err
    assert 'run this command again' in err
    assert gh.variable('PGUSER') == roles['login']  # a mixed pair: what the text is for


def test_the_read_back_is_checked(roles, tmp_path, monkeypatch, capsys):
    FakeGh(tmp_path, monkeypatch, fail=['variable get'])
    assert set_github_login(roles['login_file'], to='pipeline', repo='o/r') == 1
    assert 'run this command again' in capsys.readouterr().err


# ------------------------------------------------------- the shell versus --env-file


def test_env_conflicts_are_found_without_showing_a_password(tmp_path):
    values = {'PGHOST': 'h', 'PGUSER': 'gridpipe', 'PGPASSWORD': 'file-secret', 'PGDATABASE': 'd'}
    assert env_conflicts(values, {}) == []
    assert env_conflicts(values, {'PGUSER': 'gridpipe', 'PGHOST': 'h'}) == []
    found = env_conflicts(
        values, {'PGUSER': 'gridadmin', 'PGPASSWORD': 'shell-secret', 'PGOTHER': 'x'}
    )
    assert any('PGUSER=gridadmin' in line and 'gridpipe' in line for line in found)
    assert any('PGPASSWORD' in line for line in found)
    assert 'shell-secret' not in ' '.join(found) and 'file-secret' not in ' '.join(found)


def test_main_exits_2_when_the_shell_disagrees_with_the_file(roles, tmp_path, monkeypatch, capsys):
    gh = FakeGh(tmp_path, monkeypatch)
    monkeypatch.setenv('PGUSER', roles['admin'])
    monkeypatch.setenv('PGPASSWORD', ADMIN_PASSWORD)
    argv = ['--env-file', str(roles['login_file']), 'set-github-login', '--to', 'pipeline']
    code = cli.main(argv)
    assert code == 2
    err = capsys.readouterr().err
    assert f"your shell already has PGUSER={roles['admin']}" in err
    assert 'new window' in err
    assert ADMIN_PASSWORD not in err and LOGIN_PASSWORD not in err
    assert gh.calls() == []


def test_the_same_values_in_the_shell_are_fine(roles, tmp_path, monkeypatch, capsys):
    gh = FakeGh(tmp_path, monkeypatch)
    for key, value in read_env_file(roles['login_file']).items():
        monkeypatch.setenv(key, value)
    argv = ['--env-file', str(roles['login_file']), 'set-github-login', '--to', 'pipeline']
    code = cli.main(argv)
    assert code == 0
    assert gh.variable('PGUSER') == roles['login']


def test_without_env_file_nothing_is_checked(monkeypatch, capsys, keep_process_state):
    """CI never passes --env-file: its behaviour must not change."""
    monkeypatch.setenv('PGUSER', 'whatever')
    assert cli.main(['wait-db', '--timeout', '0', '--interval', '0']) in (0, 1)
    assert 'new window' not in capsys.readouterr().err


def test_set_github_login_needs_an_env_file(capsys, keep_process_state):
    assert cli.main(['set-github-login', '--to', 'pipeline']) == 2
    assert '--env-file' in capsys.readouterr().err


def test_to_is_required(roles, capsys):
    with pytest.raises(SystemExit) as stopped:
        cli.main(['--env-file', str(roles['login_file']), 'set-github-login'])
    assert stopped.value.code == 2


# ======================================================== added by the Tester (PR 6, 15 Dec)


@pytest.mark.parametrize('state', ['active', 'disabled_inactivity', 'disabled_fork', 'unknown', ''])
def test_only_disabled_manually_counts_as_disabled(roles, tmp_path, monkeypatch, capsys, state):
    """Break caught: `disabled_inactivity` accepted as disabled (R3 says disabled_manually only)."""
    gh = FakeGh(tmp_path, monkeypatch, workflow_state=state)
    assert set_github_login(roles['login_file'], to='pipeline', repo='o/r') == 2
    assert 'is not disabled' in capsys.readouterr().err
    assert [c['args'][0] for c in gh.calls()] == ['api']  # looked, touched nothing
    assert gh.variable('PGUSER') is None and gh.secret('PGPASSWORD') is None


def test_a_read_back_that_differs_is_reported(roles, tmp_path, monkeypatch, capsys):
    """Break caught: the read-back value is not compared. The fake accepts `variable set` and
    keeps the old value (as GitHub would for a mixed or racing update)."""
    gh = FakeGh(tmp_path, monkeypatch, variables={'PGUSER': 'someone-else'})
    gh.set_state(ignore_set=True)
    assert set_github_login(roles['login_file'], to='pipeline', repo='o/r') == 1
    err = capsys.readouterr().err
    assert "'someone-else'" in err and 'run this command again' in err


@pytest.mark.parametrize('key', ['PGHOST', 'PGUSER', 'PGPASSWORD', 'PGDATABASE'])
def test_every_database_setting_that_differs_in_the_shell_is_a_conflict(key):
    """Breaks caught: PGHOST (or PGDATABASE) left out of the conflict check."""
    values = {'PGHOST': 'h', 'PGUSER': 'u', 'PGPASSWORD': 'file-secret', 'PGDATABASE': 'd'}
    shell = dict(values, **{key: 'shell-value'})
    found = env_conflicts(values, shell)
    assert len(found) == 1 and key in found[0]
    assert 'file-secret' not in ' '.join(found)
    if key == 'PGPASSWORD':
        assert 'shell-value' not in ' '.join(found)
    assert env_conflicts(values, values) == []


@pytest.mark.parametrize('key', ['PGHOST', 'PGDATABASE'])
def test_main_exits_2_when_the_shell_has_another_server_or_database(
    roles, tmp_path, monkeypatch, capsys, key
):
    """Breaks caught: the same, through cli.main: a shell on another host or database would
    otherwise get the file's login put into GitHub for the wrong server."""
    gh = FakeGh(tmp_path, monkeypatch)
    for name, value in read_env_file(roles['login_file']).items():
        monkeypatch.setenv(name, value)
    monkeypatch.setenv(key, 'somewhere-else')
    argv = ['--env-file', str(roles['login_file']), 'set-github-login', '--to', 'pipeline']
    code = cli.main(argv)
    assert code == 2
    assert f'your shell already has {key}=somewhere-else' in capsys.readouterr().err
    assert gh.calls() == []


def test_the_admin_connection_pins_the_search_path(roles, tmp_path, monkeypatch):
    """H1: no planted look-alike in a schema named after the admin, or in public, can be found."""
    import psycopg

    FakeGh(tmp_path, monkeypatch)
    seen = []
    real = psycopg.connect

    def spy(*args, **kwargs):
        conn = real(*args, **kwargs)
        seen.append(conn.execute('SHOW search_path').fetchone()[0])
        return conn

    monkeypatch.setattr(psycopg, 'connect', spy)
    assert set_github_login(roles['login_file'], to='pipeline', repo='o/r') == 0
    assert seen and {x.replace(' ', '') for x in seen} == {'pg_catalog,pg_temp'}


@pytest.mark.parametrize('key', ['PGPORT', 'PGSSLMODE', 'PGSERVICE', 'PGOPTIONS'])
def test_port_ssl_service_and_options_in_the_shell_are_conflicts_too(key):
    values = {'PGHOST': 'h', 'PGUSER': 'u', 'PGPASSWORD': 'p', 'PGDATABASE': 'd', key: 'file'}
    found = env_conflicts(values, dict(values, **{key: 'shell'}))
    assert len(found) == 1 and key in found[0]


def test_gh_never_sees_the_database_settings_of_the_shell(tmp_path, monkeypatch):
    """L6: a password in the shell must not reach a child process that talks to GitHub."""
    from gridpipe import ghcli

    gh = FakeGh(tmp_path, monkeypatch, variables={'PGUSER': 'x'})
    for name in ('PGPASSWORD', 'PGHOST', 'PGSSLROOTCERT', 'PGOPTIONS', 'PGSERVICE'):
        monkeypatch.setenv(name, 'shell-value')
    assert ghcli.get_variable('o/r', 'PGUSER') == 'x'
    assert gh.calls()[0]['pg_env'] == []
