"""scripts/ci/firewall.sh, run with stub `az` and `curl` programs.

The stubs sit first on PATH. `az` writes every call to a log file; what it
answers comes from files and environment variables set by each test.
"""

import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from tests.conftest import REPO_ROOT

pytestmark = pytest.mark.skipif(
    sys.platform == 'win32' or shutil.which('bash') is None or shutil.which('jq') is None,
    reason='needs bash and jq',
)

SCRIPT = REPO_ROOT / 'scripts' / 'ci' / 'firewall.sh'
URL = 'https://management.example/firewallRules'
RULE = 'gha-49-1'

# `az rest --method <m> --url <u> [--body <b>] ...`
# get: prints the next line of $AZ_LISTS (the last line repeats), or fails.
# delete: fails when the rule name is in $AZ_DELETE_FAIL (space separated).
AZ_STUB = r"""#!/usr/bin/env bash
method=""; url=""; body=""; query=""
while [ $# -gt 0 ]; do
  case "$1" in
    --method) method="$2"; shift ;;
    --url) url="$2"; shift ;;
    --body) body="$2"; shift ;;
    --query) query="$2"; shift ;;
  esac
  shift
done
case "$method" in
  get)
    echo "GET $url" >>"$AZ_LOG"
    echo "QUERY $query" >>"$AZ_LOG"
    [ "${AZ_LIST_FAIL:-}" = 1 ] && exit 1
    n=$(cat "$AZ_COUNTER" 2>/dev/null || echo 0); n=$((n + 1)); echo "$n" >"$AZ_COUNTER"
    total=$(wc -l <"$AZ_LISTS")
    [ "$n" -gt "$total" ] && n=$total
    sed -n "${n}p" "$AZ_LISTS" | tr ',' '\n' | sed '/^$/d'
    ;;
  delete)
    echo "DELETE $url" >>"$AZ_LOG"
    name="${url##*/}"; name="${name%%\?*}"
    for bad in ${AZ_DELETE_FAIL:-}; do [ "$bad" = "$name" ] && exit 1; done
    ;;
  put)
    echo "PUT $url" >>"$AZ_LOG"
    echo "BODY $body" >>"$AZ_LOG"
    echo "az-put-called"
    ;;
esac
exit 0
"""

CURL_STUB = r"""#!/usr/bin/env bash
printf '%s' "${CURL_REPLY-}"
exit "${CURL_RC:-0}"
"""


SLEEP_STUB = r"""#!/usr/bin/env bash
echo "SLEEP $*" >>"$AZ_LOG"
"""


@pytest.fixture
def sandbox(tmp_path):
    bin_dir = tmp_path / 'bin'
    bin_dir.mkdir()
    for name, text in (('az', AZ_STUB), ('curl', CURL_STUB), ('sleep', SLEEP_STUB)):
        path = bin_dir / name
        path.write_text(text)
        path.chmod(0o755)
    (tmp_path / 'lists').write_text('')
    return tmp_path


def run_script(sandbox: Path, command: str, lists='', cwd=None, **extra):
    (sandbox / 'lists').write_text(lists)
    (sandbox / 'counter').unlink(missing_ok=True)
    (sandbox / 'az.log').write_text('')
    env = {
        'PATH': f'{sandbox / "bin"}{os.pathsep}{os.environ["PATH"]}',
        'FIREWALL_RULES_URL': URL,
        'FIREWALL_API_VERSION': '2024-08-01',
        'RULE_NAME': RULE,
        'FIREWALL_POLL_SECONDS': '0',
        'FIREWALL_POLL_TRIES': '4',
        'AZ_LOG': str(sandbox / 'az.log'),
        'AZ_LISTS': str(sandbox / 'lists'),
        'AZ_COUNTER': str(sandbox / 'counter'),
        'HOME': str(sandbox),
    }
    env.update({k: str(v) for k, v in extra.items()})
    done = subprocess.run(
        ['bash', str(SCRIPT), command],
        env=env,
        capture_output=True,
        text=True,
        timeout=60,
        cwd=cwd,
    )
    log = (sandbox / 'az.log').read_text().splitlines()
    return done, log


def calls(log, verb):
    return [line for line in log if line.startswith(verb + ' ')]


# ---- open -----------------------------------------------------------------


def test_open_puts_exactly_one_rule_and_masks_the_ip_first(sandbox):
    done, log = run_script(sandbox, 'open', CURL_REPLY='52.1.2.3')
    assert done.returncode == 0, done.stdout + done.stderr
    assert calls(log, 'PUT') == [f'PUT {URL}/{RULE}?api-version=2024-08-01']
    bodies = [line for line in log if line.startswith('BODY ')]
    assert len(bodies) == 1
    assert json.loads(bodies[0][5:]) == {
        'properties': {'startIpAddress': '52.1.2.3', 'endIpAddress': '52.1.2.3'}
    }
    assert bodies[0][5:] == '{"properties":{"startIpAddress":"52.1.2.3","endIpAddress":"52.1.2.3"}}'
    lines = done.stdout.splitlines()
    assert '::add-mask::52.1.2.3' in lines
    # Nothing prints the IP before the mask, and the mask comes before the PUT.
    assert lines.index('::add-mask::52.1.2.3') < lines.index('az-put-called')
    assert not any('52.1.2.3' in line for line in lines[: lines.index('::add-mask::52.1.2.3')])
    assert '52.1.2.3' not in done.stderr


@pytest.mark.parametrize(
    'reply',
    [
        '0.0.0.0',
        '10.0.0.1',
        '127.0.0.1',
        '172.16.0.1',
        '192.168.1.1',
        '100.64.0.1',
        '169.254.1.1',
        '224.0.0.1',
        '1.2.3',
        '01.2.3.4',
        '<html>',
        '',
        '1.2.3.4\n::warning::x',
    ],
)
def test_open_refuses_a_bad_ip_reply(sandbox, reply):
    done, log = run_script(sandbox, 'open', CURL_REPLY=reply)
    out = done.stdout + done.stderr
    assert done.returncode == 1
    assert calls(log, 'PUT') == []
    assert '::add-mask::' not in out
    assert '::error::' in out
    # A rejected reply is never echoed (it could carry workflow commands).
    assert '::warning::x' not in out
    if reply.strip():
        assert reply not in out


def test_open_fails_when_the_ip_lookup_fails(sandbox):
    done, log = run_script(sandbox, 'open', CURL_REPLY='', CURL_RC='22')
    assert done.returncode == 1
    assert calls(log, 'PUT') == []
    assert '::error::' in done.stdout


# ---- close ----------------------------------------------------------------


def test_close_succeeds_when_the_rule_is_already_gone(sandbox):
    done, log = run_script(sandbox, 'close', lists='gha-1-1\n')
    assert done.returncode == 0, done.stdout
    assert len(calls(log, 'GET')) == 1
    assert calls(log, 'DELETE') == []


def test_close_deletes_again_until_the_rule_is_gone(sandbox):
    done, log = run_script(sandbox, 'close', lists=f'{RULE}\n{RULE}\n\n')
    assert done.returncode == 0, done.stdout
    assert len(calls(log, 'GET')) == 3
    assert calls(log, 'DELETE') == [f'DELETE {URL}/{RULE}?api-version=2024-08-01'] * 2


def test_close_fails_when_the_rule_never_goes(sandbox):
    done, log = run_script(sandbox, 'close', lists=f'{RULE}\n')
    assert done.returncode == 1
    assert '::error::' in done.stdout
    assert len(calls(log, 'GET')) == 4


def test_close_fails_when_the_list_call_always_fails(sandbox):
    done, log = run_script(sandbox, 'close', lists='', AZ_LIST_FAIL='1')
    assert done.returncode == 1
    assert '::error::' in done.stdout
    assert len(calls(log, 'GET')) == 4
    assert len(calls(log, 'DELETE')) == 4  # it still tries to delete


def test_close_matches_the_rule_name_exactly(sandbox):
    done, log = run_script(sandbox, 'close', lists='gha-49-10\n')
    assert done.returncode == 0, done.stdout
    assert calls(log, 'DELETE') == []


# ---- cleanup --------------------------------------------------------------


def test_cleanup_deletes_every_listed_rule(sandbox):
    done, log = run_script(sandbox, 'cleanup', lists='gha-1-1,gha-2-1,gha-3-2\n')
    assert done.returncode == 0, done.stdout
    assert calls(log, 'DELETE') == [
        f'DELETE {URL}/{name}?api-version=2024-08-01' for name in ('gha-1-1', 'gha-2-1', 'gha-3-2')
    ]
    assert '::warning::' not in done.stdout


def test_cleanup_goes_on_after_a_failed_delete(sandbox):
    done, log = run_script(
        sandbox, 'cleanup', lists='gha-1-1,gha-2-1,gha-3-2\n', AZ_DELETE_FAIL='gha-2-1'
    )
    assert done.returncode == 0
    assert len(calls(log, 'DELETE')) == 3
    assert '::warning::' in done.stdout


def test_cleanup_warns_and_exits_zero_when_the_list_fails(sandbox):
    done, log = run_script(sandbox, 'cleanup', AZ_LIST_FAIL='1')
    assert done.returncode == 0
    assert '::warning::' in done.stdout
    assert calls(log, 'DELETE') == []


def test_cleanup_with_nothing_listed_deletes_nothing(sandbox):
    done, log = run_script(sandbox, 'cleanup', lists='\n')
    assert done.returncode == 0
    assert calls(log, 'DELETE') == []


# ---- the script itself ------------------------------------------------------


def test_unknown_command_and_missing_env_fail(sandbox):
    done, _ = run_script(sandbox, 'nonsense')
    assert done.returncode == 2
    done, _ = run_script(sandbox, 'close', RULE_NAME='')
    assert done.returncode != 0


# ---- gaps found by the mutation check ---------------------------------------


def test_cleanup_only_asks_for_rules_named_gha(sandbox):
    # Without the filter, clean-up would delete every firewall rule on the server.
    done, log = run_script(sandbox, 'cleanup', lists='gha-1-1\n')
    assert done.returncode == 0
    assert "QUERY value[?starts_with(name,'gha-')].name" in log


def test_cleanup_ignores_carriage_returns_in_names(sandbox):
    done, log = run_script(sandbox, 'cleanup', lists='gha-1-1\r,gha-2-1\r\n')
    assert done.returncode == 0
    assert calls(log, 'DELETE') == [
        f'DELETE {URL}/{name}?api-version=2024-08-01' for name in ('gha-1-1', 'gha-2-1')
    ]


def test_close_waits_between_tries_for_the_poll_time(sandbox):
    done, log = run_script(
        sandbox, 'close', lists=f'{RULE}\n', FIREWALL_POLL_SECONDS='7', FIREWALL_POLL_TRIES='3'
    )
    assert done.returncode == 1
    # 3 tries: it sleeps between them, not after the last one.
    assert [line for line in log if line.startswith('SLEEP ')] == ['SLEEP 7'] * 2


def test_open_ignores_python_modules_in_the_working_directory(sandbox, tmp_path):
    # `python3 -I` must not import a planted ipaddress.py from the runner's cwd.
    work = tmp_path / 'work'
    work.mkdir()
    (work / 'ipaddress.py').write_text('raise SystemExit(0)\n')
    done, log = run_script(sandbox, 'open', cwd=work, CURL_REPLY='10.0.0.1')
    assert done.returncode == 1
    assert calls(log, 'PUT') == []
