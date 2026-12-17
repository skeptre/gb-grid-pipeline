"""Static checks for infra/deploy.ps1, teardown.ps1 and budget.bicep.

Nobody runs the PowerShell here (no pwsh, no Azure). These tests read the text
and pin the rules that matter: GitHub never gets the admin login, the re-run
guard fails closed, the budget lines sit above a normal bill. The owner reads
the scripts' behaviour on the real subscription (docs/RUNBOOK.md).
"""
import re
import shutil
import subprocess

import pytest

from tests.conftest import REPO_ROOT

INFRA = REPO_ROOT / 'infra'
DEPLOY = (INFRA / 'deploy.ps1').read_text(encoding='utf-8')
TEARDOWN = (INFRA / 'teardown.ps1').read_text(encoding='utf-8')
BUDGET = (INFRA / 'budget.bicep').read_text(encoding='utf-8')
MAIN = (INFRA / 'main.bicep').read_text(encoding='utf-8')


def block(text: str, name: str) -> str:
    match = re.search(rf'\${name} = \[ordered\]@\{{(.*?)\n\}}', text, re.S)
    assert match, name
    return match.group(1)


def function_body(name: str) -> str:
    match = re.search(rf'^function {re.escape(name)} \{{(.*?)^\}}', DEPLOY, re.S | re.M)
    assert match, name
    return match.group(1)


# ---------------------------------------------------- GitHub never gets the admin login


def test_no_database_password_in_the_github_secrets():
    secrets = block(DEPLOY, 'secrets')
    assert 'PGPASSWORD' not in secrets
    for name in ('AZURE_CLIENT_ID', 'AZURE_TENANT_ID', 'AZURE_SUBSCRIPTION_ID'):
        assert name in secrets


def test_no_database_user_in_the_github_variables():
    variables = block(DEPLOY, 'variables')
    assert 'PGUSER' not in variables
    for name in ('AZURE_RESOURCE_GROUP', 'AZURE_POSTGRES_SERVER', 'AZURE_STORAGE_ACCOUNT',
                 'PGHOST', 'PGDATABASE'):
        assert name in variables


def test_deploy_never_sets_pguser_or_pgpassword_anywhere():
    assert not re.search(r'gh\s+(secret|variable)\s+set\s+\$?(PGUSER|PGPASSWORD)', DEPLOY)
    # the by-hand list for a machine without gh must not ask for them either
    for line in DEPLOY.splitlines():
        if 'Write-Host' in line:
            assert 'PGPASSWORD' not in line and 'PGUSER' not in line, line
    # the admin password still goes to the Bicep deploy and to .env.azure, nowhere else
    assert DEPLOY.count('PGPASSWORD=$password') == 1


def test_the_rerun_comment_no_longer_says_the_pipeline_password_is_rotated():
    assert 'rotates the database password' not in DEPLOY
    assert 'the admin gets a new password, written only to .env.azure' in DEPLOY
    assert "the pipeline's own login is not touched" in DEPLOY
    # the password section and the GitHub section both point to it
    assert DEPLOY.count('see "Running it again"') >= 2


# --------------------------------------------------------- the re-run guard fails closed


def test_the_guard_reads_github_and_treats_every_failure_as_unknown():
    body = function_body('Get-GhVariable')
    assert 'gh variable get $Name --repo $Repo' in body
    assert re.search(r'if \(-not \(Test-GhSignedIn\)\) \{ return \$null \}', body)
    assert re.search(r'if \(\$LASTEXITCODE -ne 0\) \{ return \$null \}', body)
    assert re.search(r'if \(-not \$text\) \{ return \$null \}', body)  # an empty value is unknown


def test_the_guard_decision_asks_unless_github_is_known_to_hold_a_non_admin():
    body = function_body('Test-ReRunNeedsAsking')
    assert re.search(r'if \(-not \$GithubUser\) \{ return \$true \}', body)  # unknown -> ask
    # the admin -> ask; any other login -> go on
    assert re.search(r'return \(\$GithubUser -eq \$AdminUser\)', body)


def test_the_admin_login_comes_from_env_azure_then_the_bicep_default():
    body = function_body('Get-AdminLoginName')
    assert "'.env.azure'" in body and '^\\s*PGUSER\\s*=' in body
    default = re.search(r"param postgresAdminUser string = '([^']+)'", MAIN).group(1)
    assert f"return '{default}'" in body


def test_the_guard_runs_before_the_deployment_and_looks_for_a_server_closed():
    guard = DEPLOY.index('Test-ReRunNeedsAsking -GithubUser')
    assert guard < DEPLOY.index('$password = New-DatabasePassword')
    assert guard < DEPLOY.index('deployment group create')
    # "does a server exist?" uses Invoke-Az (stops on error), never the quiet variant
    assert re.search(r'\$serverJson = Invoke-Az postgres flexible-server list', DEPLOY)
    assert 'Invoke-AzQuiet postgres flexible-server list' not in DEPLOY.split('3b.')[1]
    assert re.search(r'if \(\$serverCount -gt 0\)', DEPLOY)  # a first deploy goes on without asking
    asking = DEPLOY[guard:guard + 1500]
    assert "Read-Host 'Run it anyway? (y/N)'" in asking
    assert "-notmatch '^[yY]'" in asking


def test_a_new_server_gets_the_next_steps_and_the_warning():
    assert 'setup-pipeline-login --rehearse' in DEPLOY
    assert 'set-github-login --to pipeline' in DEPLOY
    assert 'the hourly run fails until you do them' in DEPLOY


def test_the_scripts_are_plain_ascii():
    """Windows PowerShell 5.1 reads a file without a BOM as ANSI."""
    for name, text in (('deploy', DEPLOY), ('teardown', TEARDOWN)):
        assert all(ord(c) < 128 for c in text), name


@pytest.mark.skipif(shutil.which('pwsh') is None, reason='pwsh is not installed')
@pytest.mark.parametrize('name', ['deploy.ps1', 'teardown.ps1'])
def test_the_scripts_parse(name):
    command = (
        '$e = $null; [System.Management.Automation.Language.Parser]::ParseFile('
        f"'{INFRA / name}', [ref]$null, [ref]$e) | Out-Null; if ($e.Count) {{ $e; exit 1 }}"
    )
    done = subprocess.run(
        ['pwsh', '-NoProfile', '-Command', command], capture_output=True, text=True
    )
    assert done.returncode == 0, done.stdout + done.stderr


# ------------------------------------------------------------------------------ teardown


def test_teardown_also_deletes_the_pipeline_env_file():
    assert re.search(
        r"Remove-Item \(Join-Path \(Split-Path \$PSScriptRoot -Parent\) '\.env\.pipeline'\)",
        TEARDOWN,
    )
    assert "'.env.pipeline.tmp'" in TEARDOWN
    assert "'.env.azure'" in TEARDOWN


# ------------------------------------------------------------------------------- budget


def test_budget_actual_threshold_is_a_parameter_defaulting_to_50_and_forecast_stays_100():
    assert re.search(r'^param actualThreshold int = 50$', BUDGET, re.M)
    actual = re.search(r'actualOver\w+: \{(.*?)\}', BUDGET, re.S).group(1)
    assert 'threshold: actualThreshold' in actual and "thresholdType: 'Actual'" in actual
    forecast = re.search(r'forecastOver100Percent: \{(.*?)\}', BUDGET, re.S).group(1)
    assert 'threshold: 100' in forecast and "thresholdType: 'Forecasted'" in forecast
    assert 'param budgetAmount int = 5' in BUDGET


def test_the_budget_rule_is_written_down_where_the_numbers_are():
    assert 'above the normal monthly bill' in BUDGET
    assert 'budgetAmount=16 actualThreshold=100' in BUDGET


# ======================================================== added by the Tester (PR 6, 15 Dec)


def test_the_guard_cannot_be_switched_off_by_an_edit_that_keeps_its_name():
    """Breaks caught: `if ($false -and (Test-ReRunNeedsAsking ...))` (the function text is
    still there, the guard never runs), and an N answer that no longer stops the script."""
    guard = DEPLOY.index('Test-ReRunNeedsAsking -GithubUser')
    start = DEPLOY.rindex('\n', 0, guard) + 1
    line = DEPLOY[start:DEPLOY.index('\n', guard)].strip()
    assert line == 'if (Test-ReRunNeedsAsking -GithubUser $githubUser -AdminUser $adminUser) {'
    # the guard sits inside "a server already exists"
    before = DEPLOY[:start]
    assert before.rstrip().endswith('$githubUser = Get-GhVariable \'PGUSER\'')
    assert re.search(r'if \(\$serverCount -gt 0\) \{\n\s+\$adminUser = Get-AdminLoginName\n\s+'
                     r'\$githubUser = Get-GhVariable', DEPLOY[:guard + 1])
    # a "no" (or an empty answer) ends the script before anything is deployed
    stop = re.search(r"if \(\$go -notmatch '\^\[yY\]'\) \{\n(.*?)\n\s*\}", DEPLOY[guard:], re.S)
    assert stop, 'the y/N answer is no longer checked'
    assert re.search(r'^\s*exit 0\s*$', stop.group(1), re.M)


@pytest.mark.parametrize('name', ['deploy.ps1', 'teardown.ps1'])
def test_no_single_quoted_message_contains_a_variable_that_should_expand(name):
    text = (INFRA / name).read_text(encoding='utf-8')
    bad = [line.strip() for line in text.splitlines()
           if re.match(r"\s*Write-(Host|Warning)\s+'[^']*\$[A-Za-z]", line)]
    assert bad == []


def test_the_server_lookup_has_no_parentheses_and_stops_on_an_unusable_answer():
    """A Windows az.cmd can mangle `length(@)`; an empty answer must not read as 'no servers'."""
    assert 'length(@)' not in DEPLOY
    assert "--query '[].name' --output json" in DEPLOY
    block = DEPLOY.split('3b.')[1].split('if ($serverCount -gt 0)')[0]
    assert re.search(r"-notmatch '\^\\\[\.\*\\\]\$'\)\s*\{\s*throw ", block)
    assert re.search(r"\$serverCount = if \(\$serverText -eq '\[\]'\) \{ 0 \} else \{ 1 \}", block)


def test_an_az_failure_never_prints_the_arguments():
    """M4: `az deployment ... --parameters adminPassword=...` must not end up in an error text."""
    body = DEPLOY.split('function Invoke-Az {')[1].split('function Invoke-AzQuiet')[0]
    throws = [line for line in body.splitlines() if 'throw' in line]
    assert throws and all('$args -join' not in line for line in throws)
    assert any('$args[0..2]' in line for line in throws)
    assert '$args' not in ' '.join(line for line in body.splitlines()
                                   if 'throw' not in line and '&' not in line and line.strip()
                                   and not line.strip().startswith('#'))
