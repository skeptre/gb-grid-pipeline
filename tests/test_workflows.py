"""Guards for the workflow files.

The pipeline workflow cannot run before it is merged, so a secret on the wrong
step, or a missing one, would only show up in production. These tests read the
YAML and check the rules that keep that from happening.
"""

import re

import pytest
import yaml

from tests.conftest import REPO_ROOT

WORKFLOWS = REPO_ROOT / '.github' / 'workflows'
SECRETS = ('PGPASSWORD', 'FIREWALL_RULES_URL', 'HEALTHCHECK_URL')


def load(name):
    return yaml.safe_load((WORKFLOWS / name).read_text(encoding='utf-8'))


@pytest.fixture(scope='module')
def pipeline():
    return load('pipeline.yml')


@pytest.fixture(scope='module')
def run_steps(pipeline):
    return pipeline['jobs']['run']['steps']


def step(steps, name):
    found = [s for s in steps if s.get('name') == name]
    assert len(found) == 1, name
    return found[0]


def test_every_action_is_pinned_to_a_full_commit_sha():
    pattern = re.compile(r'@[0-9a-f]{40}\s+#\s*v\d')
    seen = 0
    for path in sorted(WORKFLOWS.glob('*.yml')):
        for line in path.read_text(encoding='utf-8').splitlines():
            if re.match(r'\s*(-\s+)?uses:', line):
                seen += 1
                assert pattern.search(line), f'{path.name}: {line.strip()}'
    assert seen == 10  # pipeline 6, ci 3, record-samples 1


def test_no_secret_in_the_run_job_env(pipeline):
    env = pipeline['jobs']['run']['env']
    for name in SECRETS:
        assert name not in env


def test_every_database_step_sets_the_password(run_steps):
    checked = 0
    for s in run_steps:
        run = s.get('run', '')
        if 'gridpipe ' in run or 'dbt ' in run:
            checked += 1
            assert 'PGPASSWORD' in s.get('env', {}), s['name']
    # wait-db, migrate, load, backfill, dbt build, results, gold, freshness, status
    assert checked == 9


def test_every_firewall_step_calls_the_script_with_bash_and_the_url(run_steps):
    checked = 0
    for s in run_steps:
        run = s.get('run', '')
        if 'scripts/ci/firewall.sh' in run:
            checked += 1
            assert 'bash scripts/ci/firewall.sh' in run, s['name']
            assert 'FIREWALL_RULES_URL' in s.get('env', {}), s['name']
    assert checked == 3


def test_no_action_step_gets_a_secret_in_its_env(pipeline):
    for job in pipeline['jobs'].values():
        for s in job['steps']:
            if 'uses' in s:
                for name in SECRETS:
                    assert name not in s.get('env', {}), s.get('name')


def test_checkouts_do_not_keep_the_token():
    for wf in ('pipeline.yml', 'ci.yml'):
        for job in load(wf)['jobs'].values():
            for s in job['steps']:
                if s.get('uses', '').startswith('actions/checkout@'):
                    assert s.get('with', {}).get('persist-credentials') is False, (wf, s)


def test_alert_recover_and_ping_conditions(pipeline, run_steps):
    jobs = pipeline['jobs']
    assert (
        jobs['alert']['if']
        == "${{ always() && needs.run.result != 'success' && needs.run.result != 'skipped' }}"
    )
    assert (
        jobs['recover']['if']
        == "${{ !cancelled() && needs.run.result == 'success' && inputs.backfill_start == '' }}"
    )
    ping = step(run_steps, 'Ping the health check')
    assert ping['if'] == '${{ success() }}'
    assert ping['continue-on-error'] is True
    assert 'HEALTHCHECK_URL' in ping['env']
    assert '[ -n "$HEALTHCHECK_URL" ] || exit 0' in ping['run']


def test_open_step_and_the_clean_up_pair(run_steps):
    names = [s.get('name') for s in run_steps]
    open_step = step(run_steps, 'Open the database firewall for this runner')
    relogin = step(run_steps, 'Sign in to Azure again for the clean-up')
    close = step(run_steps, 'Close the database firewall')
    assert open_step['id'] == 'open'
    assert names.index(relogin['name']) + 1 == names.index(close['name'])
    for s in (relogin, close):
        assert 'always()' in s['if']
        assert "steps.open.outcome != 'skipped'" in s['if']
        assert isinstance(s['timeout-minutes'], int)
    assert relogin['uses'].startswith('azure/login@')
    assert close['timeout-minutes'] == 15
    assert step(run_steps, 'Remove firewall rules left by earlier runs')['timeout-minutes'] == 5
    assert open_step['timeout-minutes'] == 5


def test_run_job_timeouts(pipeline):
    timeout = pipeline['jobs']['run']['timeout-minutes']
    assert timeout == "${{ inputs.backfill_start != '' && 120 || 45 }}"


def test_the_loaders_exec_so_a_cancel_signal_reaches_python(run_steps):
    load_step = step(run_steps, 'Load new data')
    assert 'exec uv run gridpipe run' in load_step['run']
    backfill = step(run_steps, 'Backfill past days')
    assert 'exec uv run gridpipe backfill' in backfill['run']


def test_the_database_connection_requires_tls(pipeline):
    assert pipeline['jobs']['run']['env']['PGSSLMODE'] == 'require'
