"""No password text in the code (GitGuardian flags it, even when it is made up).

Tests make their passwords at run time (`secrets.token_urlsafe`). This scan fails if a
non-empty string literal is assigned to a name that holds a secret, if SQL text has
`PASSWORD '<text>'`, or if a string has `password=<word>`. Empty strings are fine, and so
is anything that is not a plain literal (an env lookup, a function call, a variable).
"""
import ast
import re
from pathlib import Path

from tests.conftest import REPO_ROOT

SECRET_NAME = re.compile(r'PASSWORD|PASSWD|SECRET|TOKEN', re.I)
SQL_PASSWORD = re.compile(r"PASSWORD\s+'[^'\s{%]", re.I)
INLINE_PASSWORD = re.compile(r'password=[A-Za-z0-9]', re.I)
JS_ASSIGNMENT = re.compile(
    r"""\b\w*(password|passwd|secret|token)\w*\s*[:=]\s*(['"`])[^'"`$\s][^'"`]*\2""", re.I)

PY_FOLDERS = ('src', 'tests', 'scripts')
JS_FOLDERS = ('scheduler', 'tests/js')


def _name(target) -> str:
    if isinstance(target, ast.Name):
        return target.id
    if isinstance(target, ast.Attribute):
        return target.attr
    return ''


def _is_text(node) -> bool:
    return isinstance(node, ast.Constant) and isinstance(node.value, str) and node.value != ''


def python_problems(path: Path, rel: str) -> list[str]:
    tree = ast.parse(path.read_text(encoding='utf-8'))
    found = []
    for node in ast.walk(tree):
        pairs = []  # (name, value) for every assignment-like thing
        if isinstance(node, ast.Assign):
            pairs = [(_name(t), node.value) for t in node.targets]
        elif isinstance(node, ast.AnnAssign) and node.value is not None:
            pairs = [(_name(node.target), node.value)]
        elif isinstance(node, ast.keyword) and node.arg:
            pairs = [(node.arg, node.value)]
        for name, value in pairs:
            if SECRET_NAME.search(name) and _is_text(value):
                found.append(f'{rel}:{value.lineno}: text assigned to {name}')
        if isinstance(node, ast.Constant) and isinstance(node.value, str):
            if SQL_PASSWORD.search(node.value):
                found.append(f"{rel}:{node.lineno}: PASSWORD '...' in SQL text")
            if INLINE_PASSWORD.search(node.value):
                found.append(f'{rel}:{node.lineno}: password=<word> in a string')
    return found


def js_problems(path: Path, rel: str) -> list[str]:
    found = []
    for number, line in enumerate(path.read_text(encoding='utf-8').splitlines(), 1):
        if JS_ASSIGNMENT.search(line) or INLINE_PASSWORD.search(line):
            found.append(f'{rel}:{number}: {line.strip()[:80]}')
    return found


def scan(root: Path) -> list[str]:
    found = []
    for folder in PY_FOLDERS:
        for path in sorted((root / folder).rglob('*.py')):
            if path.name == Path(__file__).name:  # its own examples and patterns
                continue
            found += python_problems(path, path.relative_to(root).as_posix())
    for folder in JS_FOLDERS:
        for pattern in ('*.js', '*.mjs'):
            for path in sorted((root / folder).rglob(pattern)):
                if 'node_modules' not in path.parts:
                    found += js_problems(path, path.relative_to(root).as_posix())
    return found


def test_no_password_text_in_the_code():
    assert scan(REPO_ROOT) == []


def test_the_scan_sees_each_kind_of_password_text(tmp_path):
    (tmp_path / 'tests').mkdir()
    (tmp_path / 'tests' / 'bad.py').write_text(
        "ADMIN_PASSWORD = 'abc'\nclient_secret: str = 'x'\nf(token='t')\n"
        "q = \"CREATE ROLE r PASSWORD 'abc'\"\nm = 'password=hunter'\n"
        "ok1 = ''\nok2 = os.environ['PASSWORD']\nok3 = make(24)\nq2 = f\"PASSWORD '{x}'\"\n",
        encoding='utf-8')
    (tmp_path / 'scheduler').mkdir()
    (tmp_path / 'scheduler' / 'bad.mjs').write_text(
        "const apiToken = 'abc';\nconst ok = process.env.TOKEN;\n", encoding='utf-8')
    found = scan(tmp_path)
    assert len(found) == 6, found
    assert not any(':6:' in f or ':7:' in f or ':8:' in f or ':9:' in f for f in found
                   if f.startswith('tests/bad.py'))
