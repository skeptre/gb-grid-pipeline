import subprocess
import sys

CHILD = """
import sys, time
from gridpipe.cli import install_signal_handlers

install_signal_handlers()
print('ready', flush=True)
try:
    time.sleep(30)
except KeyboardInterrupt:
    sys.exit(3)
"""


def test_sigterm_becomes_keyboard_interrupt():
    child = subprocess.Popen(
        [sys.executable, '-c', CHILD], stdout=subprocess.PIPE, text=True
    )
    try:
        assert child.stdout.readline().strip() == 'ready'
        child.terminate()  # SIGTERM
        assert child.wait(timeout=10) == 3
    finally:
        child.kill()
        child.stdout.close()
