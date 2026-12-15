"""The docs describe what a deploy.ps1 re-run really does.

Since the pipeline login (#19), deploy.ps1 never writes PGUSER or PGPASSWORD to
GitHub. The admin password goes to .env.azure only. The older text said a re-run
set PGPASSWORD in GitHub, and told the owner to copy the password there by hand.
That would put the admin password back into GitHub.
"""
import re

from tests.conftest import REPO_ROOT

AZURE = (REPO_ROOT / 'docs' / 'AZURE_SETUP.md').read_text(encoding='utf-8')
RUNBOOK = (REPO_ROOT / 'docs' / 'RUNBOOK.md').read_text(encoding='utf-8')
DEPLOY = (REPO_ROOT / 'infra' / 'deploy.ps1').read_text(encoding='utf-8')


def flat(text: str) -> str:
    return ' '.join(text.split())


def sentences(text: str):
    return re.split(r'(?<=[.;:])\s+|\n\s*\n', text)


# A sentence that says a re-run puts the password or the login in GitHub, or tells
# the owner to copy the password there. `never PGUSER or PGPASSWORD` is allowed.
BAD = [
    re.compile(r'(sets?|rotates?|updates?|writes?)\b[^.]*\bPGPASSWORD\b[^.]*\b(secret|GitHub)',
               re.I),
    re.compile(r'(sets?|rotates?|updates?)\b[^.]*\bPGUSER\b[^.]*\bvariables?\b', re.I),
    re.compile(r'copy\b[^.]*\bPGPASSWORD\b[^.]*\b(into|to)\b[^.]*\bGitHub', re.I),
]


def offences(text: str) -> list[str]:
    found = []
    for sentence in sentences(flat(text)):
        if re.search(r'\b(never|not|no)\b[^.]*\bPG(USER|PASSWORD)\b', sentence, re.I):
            continue
        if any(rule.search(sentence) for rule in BAD):
            found.append(sentence)
    return found


def test_the_script_really_leaves_the_database_login_out_of_github():
    # the facts the docs rest on
    assert re.search(r'Not set here: PGUSER and PGPASSWORD', DEPLOY)
    variables = re.search(r'\$variables = \[ordered\]@\{.*?\n\}', DEPLOY, re.S).group(0)
    secrets = re.search(r'\$secrets = \[ordered\]@\{.*?\n\}', DEPLOY, re.S).group(0)
    assert 'PGUSER' not in variables
    assert 'PGPASSWORD' not in secrets


def rerun_text(text: str) -> str:
    """What the docs say about re-running the script (not about `set-github-login`)."""
    start = text.find('### Running the script again')
    parts = [text[start:text.index('\n### ', start + 5)]] if start >= 0 else []
    parts += [p for p in re.split(r'\n\s*\n', text) if 'deploy.ps1' in p]
    return '\n\n'.join(parts)


def test_the_docs_never_say_a_rerun_puts_the_password_in_github():
    assert 'Running the script again' in AZURE
    assert offences(rerun_text(AZURE)) == []
    assert offences(rerun_text(RUNBOOK)) == []


def test_the_old_text_would_be_caught():
    old = (
        'Each run makes a new database password and sets it on the server. '
        'It sets the `PGPASSWORD` secret and the `PGUSER` and `PGHOST` variables again. '
        'Every hourly run fails until you copy `PGPASSWORD` into the GitHub secret by hand.'
    )
    assert len(offences(old)) == 2


def test_the_rerun_section_says_what_the_script_does_now():
    start = AZURE.index('### Running the script again')
    text = flat(AZURE[start:AZURE.index('\n### ', start + 5)])
    assert 'written only to `.env.azure`' in text
    assert 'never `PGUSER` or `PGPASSWORD`' in text
    assert 'Run it anyway? (y/N)' in text
    assert 'step 9' in text
