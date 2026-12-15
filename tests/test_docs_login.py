"""The docs for the pipeline login say what the code and the scripts do.

A command in the docs that writes to the database must use the pipeline
login's file (.env.pipeline). One that runs with the admin's file creates
admin-owned objects, and the next hourly run fails on them.
"""
import re

from tests.conftest import REPO_ROOT

RUNBOOK = (REPO_ROOT / 'docs' / 'RUNBOOK.md').read_text(encoding='utf-8')
README = (REPO_ROOT / 'README.md').read_text(encoding='utf-8')
AZURE = (REPO_ROOT / 'docs' / 'AZURE_SETUP.md').read_text(encoding='utf-8')
ENV_EXAMPLE = (REPO_ROOT / '.env.example').read_text(encoding='utf-8')
DECISIONS = REPO_ROOT / 'docs' / 'decisions'

WRITING = re.compile(r'\b(replay|migrate|backfill|run|dbt build)\b')
ADMIN_ONLY = ('setup-pipeline-login', 'set-github-login')


def section(text: str, heading: str) -> str:
    """The text under one `##` heading, with line breaks and runs of spaces collapsed."""
    match = re.search(rf'^## {re.escape(heading)}\n(.*?)(?=^## |\Z)', text, re.S | re.M)
    assert match, heading
    return ' '.join(match.group(1).split())


def flat(text: str) -> str:
    return ' '.join(text.split())


def test_every_command_that_writes_uses_the_pipeline_file():
    for name, text in (('RUNBOOK', RUNBOOK), ('README', README)):
        for number, line in enumerate(text.splitlines(), 1):
            if '--env-file .env.azure' not in line or any(w in line for w in ADMIN_ONLY):
                continue
            after = line.split('--env-file .env.azure', 1)[1]
            assert not WRITING.search(after), f'{name}:{number}: {line}'


def test_the_shell_loader_and_the_undo_steps_use_the_pipeline_file():
    assert 'Get-Content .env.pipeline' in RUNBOOK
    assert 'Get-Content .env.azure' not in RUNBOOK
    assert 'uv run gridpipe --env-file .env.pipeline replay --source fuelhh' in RUNBOOK
    assert RUNBOOK.count('uv run gridpipe --env-file .env.pipeline migrate') == 2
    assert 'docker run --rm --env-file .env.pipeline' in README


def test_the_owner_procedure_starts_with_when_to_do_it():
    text = section(RUNBOOK, 'Switch to the pipeline login')
    first = text[:400]
    assert '#17, #18, #19 and #20 are merged to master' in first
    assert 'one automatic hourly run' in first and 'green' in first
    for step in (
        '--check', '--rehearse', 'rehearsal OK, rolled back', 'set-github-login --to pipeline',
        'gh workflow disable pipeline.yml', 'gh workflow enable pipeline.yml',
    ):
        assert step in text, step
    # every unfinished run counts, not only the one in progress
    assert '''select(.status != "completed")''' in text
    assert 'new window' in text
    assert text.index('--check') < text.index('--rehearse') < text.index('set-github-login')
    assert 'last automatic hourly run is green' in text
    assert 'No backfill or hand-run migration' in text


def test_the_repair_entry_is_the_first_step_for_permission_errors():
    title = 'A run fails with "permission denied for ..." or "must be owner of ..."'
    text = section(RUNBOOK, title)
    assert 'setup-pipeline-login' in text and '--check' in text
    assert 'disable' in text.lower()
    assert 'Nothing is undone' in text
    assert '.env.azure` by mistake' in text


def test_rotate_rollback_and_remove_entries_have_the_right_order():
    rotate = section(RUNBOOK, 'Rotate the pipeline password').lower()
    assert rotate.index('disable') < rotate.index('--rotate') < rotate.index('set-github-login')
    back = section(RUNBOOK, 'Go back to the admin login')
    assert back.index('set-github-login --to admin') < back.lower().index('enable the workflow')
    assert 'needs no database change' in back
    remove = section(RUNBOOK, 'Remove the pipeline login')
    assert remove.index('set-github-login --to admin') < remove.index('--undo')


def test_the_month_13_budget_step():
    text = section(RUNBOOK, 'Month 13 budget')
    assert '13 Dec 2027' in text and '13 Dec 2026' in text
    assert 'budgetAmount=16 actualThreshold=100' in text
    assert 'first paid month' in text and 'real bill' in text
    assert '-BudgetEmail' in text and 'reset' in text
    assert 'budgetStartDate' in text
    assert '(#month-13-budget)' in section(RUNBOOK, 'Account and money')


def test_azure_setup_order_and_the_lists_of_secrets_and_variables():
    deploy = AZURE.index('.\\infra\\deploy.ps1')
    setup = AZURE.index('setup-pipeline-login')
    assert deploy < setup < AZURE.index('set-github-login --to pipeline')
    secrets = re.search(r'\*\*Secrets:\*\*([^\n]*)', AZURE).group(1)
    variables = re.search(r'\*\*Variables:\*\*([^\n]*)', AZURE).group(1)
    assert 'PGPASSWORD' not in secrets and 'PGUSER' not in variables
    assert '3 secrets and 5 variables' in AZURE
    assert 'Set by `gridpipe set-github-login`' in flat(AZURE)


def test_no_doc_says_a_rerun_rotates_the_pipelines_password():
    for text in (README, AZURE, RUNBOOK):
        assert 'rotates the database password' not in text
    assert 'admin gets a new password, written only to `.env.azure`' in flat(AZURE)


def test_the_decisions():
    adr9 = (DECISIONS / '0009-pipeline-has-its-own-database-login.md').read_text(encoding='utf-8')
    adr9 = flat(adr9)
    for word in ('deliberately not secret', 'CREATE', 'ownership', 'Entra', 'Fallback'):
        assert word in adr9, word
    assert 'skip the database CREATE grant' in adr9
    adr6 = (DECISIONS / '0006-database-password-now-entra-later.md').read_text(encoding='utf-8')
    assert 'partly superseded by 0009' in flat(adr6).lower()


def test_env_example_points_to_the_pipeline_file():
    assert '.env.pipeline' in ENV_EXAMPLE


def test_in_the_runbook_only_the_two_admin_commands_use_the_admin_file():
    """M1: every other command line uses .env.pipeline (the admin file is for two commands)."""
    for number, line in enumerate(RUNBOOK.splitlines(), 1):
        if '--env-file .env.azure' not in line:
            continue
        ok = 'setup-pipeline-login' in line or 'set-github-login --to admin' in line
        assert ok, f'RUNBOOK:{number}: {line}'


def test_after_a_leak_the_runbook_says_rotate_never_the_admin():
    back = section(RUNBOOK, 'Go back to the admin login')
    assert 'Not if the pipeline password may have leaked: rotate instead' in back
    assert 'Never fall back to the admin after a leak' in back
    adr = flat((DECISIONS / '0009-pipeline-has-its-own-database-login.md').read_text(
        encoding='utf-8'))
    assert 'The admin runs the login\'s code' in adr and 'rotate the password' in adr
    assert 'range type would break the switch' in adr


def test_the_switch_ends_with_the_admin_password_rotation_after_the_first_green_run():
    switch = section(RUNBOOK, 'Switch to the pipeline login')
    step = re.search(r'9\. (.*?) 10\.', switch).group(1)
    assert 'On the day of the switch, after the first green automatic hourly run' in step
    assert 're-run `.\\infra\\deploy.ps1` from master' in step
    assert 'new admin password' in step


def test_the_runbook_names_the_guard_the_windows_limit_and_the_rotate_sessions():
    switch = section(RUNBOOK, 'Switch to the pipeline login')
    assert 'gridpipe-login=<name>' in switch and 'exit code 2' in switch
    assert '0600` does nothing' in switch and 'only you can read' in switch
    assert 'ends all of its open sessions' in section(RUNBOOK, 'Rotate the pipeline password')


def test_the_guard_is_described_as_a_mistake_catcher_and_repair_turns_it_on():
    switch = section(RUNBOOK, 'Switch to the pipeline login')
    assert 'catches mistakes, not an attacker who holds the pipeline login' in switch
    assert 'A repair (the setup without flags) turns the guard on' in switch
    assert 'secret history' not in RUNBOOK
    adr = flat((DECISIONS / '0009-pipeline-has-its-own-database-login.md').read_text(
        encoding='utf-8'))
    assert 'not an attacker who holds the login' in adr
