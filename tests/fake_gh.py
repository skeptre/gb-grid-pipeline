"""A fake `gh` for tests: a script put first on PATH that records every call.

The real GitHub CLI is never run by the tests. The fake keeps its state in a
folder (FAKE_GH_DIR): the workflow state, the variables, the secrets it was
given (the exact bytes from stdin), and a log of every call.
"""
import base64
import json
import stat
import sys
from pathlib import Path

SCRIPT = '''#!{python}
import base64, json, os, sys
folder = os.environ['FAKE_GH_DIR']
state_path = os.path.join(folder, 'state.json')
state = json.load(open(state_path))
args = sys.argv[1:]
stdin = b''
if args[:2] == ['secret', 'set']:
    stdin = sys.stdin.buffer.read()
with open(os.path.join(folder, 'calls.jsonl'), 'a') as log:
    log.write(json.dumps({{'args': args, 'stdin': base64.b64encode(stdin).decode(),
                          'pg_env': sorted(k for k in os.environ if k.startswith('PG'))}}) + '\\n')
if ' '.join(args[:2]) in state['fail']:
    sys.stderr.write('fake gh: told to fail\\n')
    sys.exit(1)
if args[:1] == ['api'] and args[-2:] == ['--jq', '.state']:
    print(state['workflow_state'])
elif args[:2] == ['variable', 'get']:
    name = args[2]
    if name not in state['variables']:
        sys.stderr.write('fake gh: variable not found\\n')
        sys.exit(1)
    print(state['variables'][name])
elif args[:2] == ['variable', 'set']:
    if not state.get('ignore_set'):
        state['variables'][args[2]] = args[args.index('--body') + 1]
elif args[:2] == ['secret', 'set']:
    state['secrets'][args[2]] = base64.b64encode(stdin).decode()
else:
    sys.stderr.write('fake gh: unexpected call ' + repr(args) + '\\n')
    sys.exit(3)
json.dump(state, open(state_path, 'w'))
'''


class FakeGh:
    def __init__(self, tmp_path: Path, monkeypatch, *, workflow_state='disabled_manually',
                 variables=None, fail=()):
        self.folder = tmp_path / 'fake-gh'
        bin_dir = self.folder / 'bin'
        bin_dir.mkdir(parents=True)
        script = bin_dir / 'gh'
        script.write_text(SCRIPT.format(python=sys.executable), encoding='utf-8')
        script.chmod(script.stat().st_mode | stat.S_IXUSR)
        self.state_path = self.folder / 'state.json'
        self.set_state(workflow_state=workflow_state, variables=dict(variables or {}),
                       secrets={}, fail=list(fail))
        monkeypatch.setenv('FAKE_GH_DIR', str(self.folder))
        monkeypatch.setenv('PATH', f'{bin_dir}:/usr/bin:/bin')

    def set_state(self, **changes):
        state = json.loads(self.state_path.read_text()) if self.state_path.exists() else {}
        state.update(changes)
        self.state_path.write_text(json.dumps(state))

    @property
    def state(self):
        return json.loads(self.state_path.read_text())

    def variable(self, name):
        return self.state['variables'].get(name)

    def secret(self, name):
        value = self.state['secrets'].get(name)
        return None if value is None else base64.b64decode(value)

    def calls(self):
        path = self.folder / 'calls.jsonl'
        if not path.exists():
            return []
        rows = [json.loads(line) for line in path.read_text().splitlines()]
        return [{'args': r['args'], 'stdin': base64.b64decode(r['stdin']),
                 'pg_env': r.get('pg_env', [])} for r in rows]


def no_gh(tmp_path: Path, monkeypatch):
    """PATH with no `gh` at all (python's own folder is not needed to run the tests)."""
    empty = tmp_path / 'empty-bin'
    empty.mkdir()
    monkeypatch.setenv('PATH', str(empty))
