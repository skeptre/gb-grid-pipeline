"""The GitHub CLI (`gh`), called as a program.

Only used by the owner's commands (`set-github-login`, `setup-pipeline-login
--undo`), never by the hourly run. A secret goes in through stdin, as the exact
bytes: `--body` would show it in the process list, and a PowerShell pipe adds a
newline that would end up inside the secret.
"""
from __future__ import annotations

import os
import subprocess

TIMEOUT_SECONDS = 60


class GhUnavailable(Exception):
    """gh is not installed, not signed in, or the call failed."""


def _without_database_settings() -> dict[str, str]:
    """The shell's environment minus every PG* key: gh has no use for a database password."""
    return {k: v for k, v in os.environ.items() if not k.upper().startswith('PG')}


def run_gh(*args: str, stdin: bytes | None = None) -> str:
    """Run `gh` and return its output. Raises GhUnavailable if it cannot run or fails."""
    try:
        done = subprocess.run(
            ['gh', *args], input=stdin, capture_output=True, timeout=TIMEOUT_SECONDS, check=False,
            env=_without_database_settings(),
        )
    except FileNotFoundError as exc:
        raise GhUnavailable('the gh CLI is not installed') from exc
    except subprocess.TimeoutExpired as exc:
        raise GhUnavailable('gh did not answer in time') from exc
    if done.returncode != 0:
        # gh's error text can name the repository; it is for the owner's own terminal.
        detail = done.stderr.decode('utf-8', 'replace').strip().splitlines()[:1]
        what = ' '.join(args[:2])
        raise GhUnavailable(f'gh {what} failed ({detail[0] if detail else "no message"})')
    return done.stdout.decode('utf-8', 'replace').strip()


def get_variable(repo: str, name: str) -> str:
    return run_gh('variable', 'get', name, '--repo', repo)
