import json
import logging
import signal
import subprocess
import sys
from contextlib import nullcontext
from datetime import date

import psycopg
import pytest

from gridpipe import cli, export
from gridpipe.ingest import RunResult
from tests.helpers import create_empty_gold

CHILD = """
import sys, time
from gridpipe.cli import install_signal_handlers

install_signal_handlers()
try:
    print('ready', flush=True)  # inside the try: a SIGTERM right after it is caught too
    time.sleep(30)
except KeyboardInterrupt:
    sys.exit(3)
"""


@pytest.mark.skipif(sys.platform == 'win32', reason='needs POSIX signals')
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


def test_azure_request_logs_are_quiet(keep_process_state):
    # The root logger is at INFO (as basicConfig leaves it), the azure logger inherits it.
    logging.getLogger().setLevel(logging.INFO)
    for verbose in (False, True):
        logging.getLogger('azure').setLevel(logging.NOTSET)
        cli.configure_logging(verbose)
        assert logging.getLogger('azure').getEffectiveLevel() >= logging.WARNING
        http_log = logging.getLogger('azure.core.pipeline.policies.http_logging_policy')
        assert not http_log.isEnabledFor(logging.INFO)


# ------------------------------------------------------------ backfill command


def test_backfill_arguments_are_parsed():
    args = cli.build_parser().parse_args(
        ['backfill', '--start', '2026-12-01', '--end', '2026-12-07', '--sources', 'fuelhh,freq']
    )
    assert args.start == date(2026, 12, 1)
    assert args.end == date(2026, 12, 7)
    assert args.sources == ('fuelhh', 'freq')


def test_main_runs_the_backfill(monkeypatch, capsys, keep_process_state):
    seen = {}

    def fake_backfill(settings, start, end, *, sources, conn):
        seen.update(start=start, end=end, sources=sources)
        return RunResult(run_id=7, status='success')

    old_handler = signal.getsignal(signal.SIGTERM)
    logging.getLogger().setLevel(logging.INFO)
    logging.getLogger('azure').setLevel(logging.NOTSET)
    monkeypatch.setattr('gridpipe.db.connect', lambda: nullcontext(object()))
    monkeypatch.setattr('gridpipe.db.check_pipeline_login', lambda conn: None)  # no database here
    monkeypatch.setattr('gridpipe.ingest.backfill', fake_backfill)
    code = cli.main(
        ['backfill', '--start', '2026-12-01', '--end', '2026-12-07', '--sources', 'fuelhh,freq']
    )
    assert code == 0
    # main() sets up the signal handler and the quiet Azure logging.
    handler = signal.getsignal(signal.SIGTERM)
    assert handler is not old_handler
    with pytest.raises(KeyboardInterrupt):
        handler(signal.SIGTERM, None)
    assert logging.getLogger('azure').getEffectiveLevel() >= logging.WARNING
    assert seen == {
        'start': date(2026, 12, 1), 'end': date(2026, 12, 7), 'sources': ('fuelhh', 'freq')
    }
    assert 'run 7: SUCCESS' in capsys.readouterr().out


@pytest.mark.parametrize('arguments', [
    ['backfill', '--start', 'not-a-date', '--end', '2026-12-07'],
    ['backfill', '--start', '2026-12-01'],
    ['backfill', '--start', '2026-12-01', '--end', '2026-12-07', '--sources', 'nonsense'],
])
def test_bad_backfill_arguments_exit_with_2(arguments):
    with pytest.raises(SystemExit) as stopped:
        cli.build_parser().parse_args(arguments)
    assert stopped.value.code == 2


def test_status_command_prints_the_database_size(monkeypatch, capsys, tmp_path, keep_process_state):
    page = {
        'last_run': {'status': 'success'},
        'database': {'size_bytes': 5 * 1024**2,
                     'largest_tables': [{'name': 'bronze.elexon_freq', 'size_bytes': 3 * 1024**2}]},
    }
    written = []
    monkeypatch.setattr('gridpipe.db.connect', lambda: nullcontext(object()))
    monkeypatch.setattr('gridpipe.db.check_pipeline_login', lambda conn: None)  # no database here
    monkeypatch.setattr('gridpipe.status.build_status', lambda conn: page)
    monkeypatch.setattr('gridpipe.status.write_site', lambda out, status: written.append(out))
    monkeypatch.setattr('gridpipe.export.build_export', lambda conn, now: {})

    assert cli.main(['status', '--out', str(tmp_path / 'site')]) == 0

    output = capsys.readouterr().out
    assert 'status page written to' in output and '(last run: success)' in output
    assert 'database 5.0 MB; largest: bronze.elexon_freq 3.0 MB' in output
    assert written == [tmp_path / 'site']


# ------------------------------------------------- the dashboard export inside `status`


@pytest.fixture
def status_run(db_conn, monkeypatch, tmp_path, keep_process_state):
    """Run `gridpipe status --out` against the test database; returns (exit code, out folder)."""
    monkeypatch.setattr('gridpipe.db.connect', lambda: nullcontext(db_conn))
    out = tmp_path / 'site'

    def run():
        return cli.main(['status', '--out', str(out)]), out

    return run


def read_json(path):
    return json.loads(path.read_text(encoding='utf-8'))


def assert_page_written_with_warning(out, category, caplog):
    page = read_json(out / 'status.json')
    assert (out / 'index.html').exists()
    assert page['dashboard_export'] == {'ok': False, 'category': category}
    assert page['verdict']['state'] in ('warn', 'fail')
    assert f'Dashboard data was not updated ({category}).' in page['verdict']['details']
    assert sorted(p.name for p in (out / 'data').iterdir()) == ['meta.json']
    assert read_json(out / 'data' / 'meta.json')['export_error'] == category
    # The traceback and the category are in the CI log.
    assert any(f'({category})' in r.getMessage() and r.exc_info for r in caplog.records)


@pytest.mark.parametrize(('error', 'category'), [
    (KeyError('column'), 'other'),
    (TypeError('bad value'), 'other'),
    (psycopg.OperationalError('connection lost'), 'database'),
    (OSError('disk full'), 'io'),
])
def test_an_export_error_never_stops_the_status_page(
    status_run, monkeypatch, caplog, capsys, error, category
):
    def broken(conn, now):
        raise error

    monkeypatch.setattr('gridpipe.export.build_export', broken)

    code, out = status_run()

    assert code == 0
    assert_page_written_with_warning(out, category, caplog)
    assert f'::warning::Dashboard data was not updated ({category})' in capsys.readouterr().out


def test_a_failed_file_write_is_an_io_error(status_run, monkeypatch, caplog):
    real = export.write_files

    def write(data_dir, files):
        if 'daily_summary.json' in files:
            raise OSError('read-only file system')
        real(data_dir, files)  # the error meta.json goes through the same function

    monkeypatch.setattr('gridpipe.export.write_files', write)

    code, out = status_run()

    assert code == 0
    assert_page_written_with_warning(out, 'io', caplog)


def test_a_slow_export_query_becomes_a_timeout(status_run, db_conn, monkeypatch, caplog):
    create_empty_gold(db_conn)
    monkeypatch.setattr('gridpipe.export.STATEMENT_TIMEOUT', '100ms')
    monkeypatch.setitem(
        export.QUERIES, 'daily_summary', 'SELECT pg_sleep(5) WHERE %(first_day)s IS NOT NULL')

    code, out = status_run()

    assert code == 0
    assert_page_written_with_warning(out, 'timeout', caplog)


def test_a_working_export_writes_the_data_next_to_the_page(status_run, db_conn, capsys):
    create_empty_gold(db_conn)

    code, out = status_run()

    assert code == 0
    page = read_json(out / 'status.json')
    assert 'dashboard_export' not in page
    assert not any('Dashboard data' in line for line in page['verdict']['details'])
    assert sorted(p.name for p in (out / 'data').iterdir()) == [
        'carbon_regional_daily.json', 'daily_summary.json', 'frequency_halfhourly_90d.json',
        'halfhourly_90d.json', 'meta.json', 'wind_forecast_error_daily.json']
    assert read_json(out / 'data' / 'meta.json')['export_error'] is None
    assert 'dashboard data written (6 files)' in capsys.readouterr().out
