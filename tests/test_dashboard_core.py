"""The dashboard's calculations and wording run in node (tests/js/dashboard_core.test.mjs), because
the page is JavaScript. This wrapper runs them in the same way test_status_page runs `node --check`:
it skips when node is missing, and fails when CI=true."""
import os
import shutil
import subprocess

import pytest

from tests.conftest import REPO_ROOT


def test_dashboard_core_node_tests_pass():
    node = shutil.which('node')
    if node is None:
        if os.environ.get('CI') == 'true':
            pytest.fail('node is needed to test the dashboard calculations, and CI has none')
        pytest.skip('node is not installed')
    test_file = REPO_ROOT / 'tests' / 'js' / 'dashboard_core.test.mjs'
    result = subprocess.run(
        [node, '--test', str(test_file)], capture_output=True, text=True, cwd=REPO_ROOT
    )
    assert result.returncode == 0, result.stdout + result.stderr
