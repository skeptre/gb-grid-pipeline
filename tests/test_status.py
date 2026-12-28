import json
import secrets
from datetime import UTC, datetime, timedelta

import pytest
import yaml

from gridpipe.config import Settings
from gridpipe.dbt_results import record_dbt_results
from gridpipe.ingest import replay
from gridpipe.status import (
    FRESHNESS_HOURS,
    SOURCE_LABELS,
    SOURCES,
    build_status,
    format_database,
    freshness,
    problems,
    verdict,
    write_site,
)
from tests.conftest import FIXTURES, REPO_ROOT

NOW = datetime(2026, 12, 9, 19, 5, tzinfo=UTC)
T1 = datetime(2026, 12, 9, 18, 0, tzinfo=UTC)
T2 = datetime(2026, 12, 9, 18, 30, tzinfo=UTC)


def run_results(tmp_path, invocation='inv-1', statuses=('pass', 'pass', 'fail')):
    results = [
        {'unique_id': f'test.gb_grid.check_{i}', 'status': s, 'failures': int(s == 'fail'),
         'message': None, 'execution_time': 0.0123}
        for i, s in enumerate(statuses)
    ]
    results.append({'unique_id': 'model.gb_grid.silver_demand', 'status': 'success',
                    'execution_time': 0.2})
    results.append({'unique_id': 'unit_test.gb_grid.int_settlement_days.clock', 'status': 'pass',
                    'execution_time': 0.1})
    path = tmp_path / f'{invocation}.json'
    path.write_text(json.dumps({
        'metadata': {'invocation_id': invocation, 'generated_at': '2026-12-09T19:04:00.5Z'},
        'results': results,
    }))
    return path


def write_results(tmp_path, results, invocation='inv-m'):
    path = tmp_path / f'{invocation}.json'
    path.write_text(json.dumps({
        'metadata': {'invocation_id': invocation, 'generated_at': '2026-12-09T19:04:00.5Z'},
        'results': results,
    }))
    return path


def test_record_dbt_results_keeps_tests_and_models_once(db_conn, tmp_path):
    path = run_results(tmp_path)
    assert record_dbt_results(db_conn, path) == 5  # 3 data tests, 1 unit test, 1 model
    assert record_dbt_results(db_conn, path) == 0  # same invocation again: nothing new
    kinds = dict(db_conn.execute(
        'SELECT resource_type, count(*) FROM ops.dbt_test_results GROUP BY 1'
    ).fetchall())
    assert kinds == {'test': 3, 'unit_test': 1, 'model': 1}


def test_a_model_error_reaches_the_status(db_conn, tmp_path):
    record_dbt_results(db_conn, write_results(tmp_path, [
        {'unique_id': 'model.gb_grid.silver_demand', 'status': 'error', 'execution_time': 0.2,
         'message': 'Database Error'},
        {'unique_id': 'model.gb_grid.silver_freq', 'status': 'success', 'execution_time': 0.2},
        {'unique_id': 'model.gb_grid.gold_x', 'status': 'skipped', 'execution_time': 0},
        {'unique_id': 'test.gb_grid.not_null_silver_demand_id', 'status': 'skipped'},
        {'unique_id': 'test.gb_grid.unique_silver_demand_id', 'status': 'skipped'},
        {'unique_id': 'test.gb_grid.ok_test', 'status': 'pass', 'failures': 0},
    ]))

    dbt = build_status(db_conn, now=NOW)['dbt']

    assert dbt['models_errored'] == 1
    assert dbt['models_failed'] == ['silver_demand']
    assert dbt['models_skipped'] == 1
    assert dbt['skipped'] == 2
    assert (dbt['passed'], dbt['failed'], dbt['errored']) == (1, 0, 0)  # tests only
    assert dbt['not_passing'] == []


def test_both_dbt_error_spellings_count_as_errors(db_conn, tmp_path):
    # dbt writes 'error' for most failures and 'runtime error' for some (for example a
    # test that cannot compile). Both must reach the counts, for tests and for models.
    record_dbt_results(db_conn, write_results(tmp_path, [
        {'unique_id': 'test.gb_grid.t_error', 'status': 'error', 'failures': None},
        {'unique_id': 'test.gb_grid.t_runtime', 'status': 'runtime error', 'failures': None},
        {'unique_id': 'model.gb_grid.m_error', 'status': 'error'},
        {'unique_id': 'model.gb_grid.m_runtime', 'status': 'runtime error'},
    ]))
    dbt = build_status(db_conn, now=NOW)['dbt']
    assert dbt['errored'] == 2
    assert dbt['not_passing'] == ['t_error', 't_runtime']
    assert dbt['models_errored'] == 2
    assert dbt['models_failed'] == ['m_error', 'm_runtime']


def test_pass_rate_counts_tests_only(db_conn, tmp_path):
    record_dbt_results(db_conn, write_results(tmp_path, [
        {'unique_id': 'test.gb_grid.a', 'status': 'pass', 'failures': 0},
        {'unique_id': 'test.gb_grid.b', 'status': 'fail', 'failures': 1},
        {'unique_id': 'model.gb_grid.m1', 'status': 'success'},
        {'unique_id': 'model.gb_grid.m2', 'status': 'success'},
        {'unique_id': 'seed.gb_grid.s1', 'status': 'success'},
    ]))
    assert build_status(db_conn, now=NOW)['dbt']['pass_rate_7d'] == 50.0


def test_seven_day_window_follows_the_time_given_not_the_database_clock(db_conn, tmp_path):
    # The results are from 9 Dec. Measured from 9 Dec they count; eight days later they
    # do not. Before this, the window used the database's clock, so this file's tests
    # broke a week after the fixture date.
    record_dbt_results(db_conn, write_results(tmp_path, [
        {'unique_id': 'test.gb_grid.a', 'status': 'pass', 'failures': 0},
    ]))
    assert build_status(db_conn, now=NOW)['dbt']['pass_rate_7d'] == 100.0
    assert build_status(db_conn, now=NOW + timedelta(days=8))['dbt']['pass_rate_7d'] is None


def test_build_status_shape_and_counts(db_conn, tmp_path, monkeypatch):
    settings = Settings(data_dir=tmp_path)
    replay(
        settings, 'fuelhh', [FIXTURES / 'fuelhh_2026-12-09.json'], conn=db_conn, fetched_at=T1
    )
    db_conn.execute(
        'INSERT INTO ops.pipeline_runs '
        '(trigger, status, finished_at, rows_inserted, error_message) '
        "VALUES ('schedule', 'failed', now(), 5, "
        "'fuelhh [database]: OperationalError: could not reach db.example.test; "
        "freq [api_error]: FetchError: https://data.example.test/FREQ failed')"
    )
    record_dbt_results(db_conn, run_results(tmp_path))
    monkeypatch.setenv('PGHOST', 'db.example.test')

    status = build_status(db_conn, now=NOW)

    assert status['generated_at'] == '2026-12-09T19:05:00Z'
    assert status['last_run']['status'] == 'failed'
    # Only the failed part and a fixed category are published, never the error text.
    assert 'error_message' not in status['last_run']
    assert status['last_run']['problems'] == [
        {'part': 'fuelhh', 'category': 'database'},
        {'part': 'freq', 'category': 'api_error'},
    ]
    published = json.dumps(status)
    for private in ('db.example.test', 'OperationalError', 'FetchError', 'could not reach'):
        assert private not in published
    assert [r['trigger'] for r in status['recent_runs']] == ['schedule']  # replay runs left out
    fuel = next(s for s in status['sources'] if s['name'] == 'fuelhh')
    assert fuel['rows_24h'] == 960 and fuel['revised_7d'] == 0
    assert fuel['newest_period'] == '2026-12-09T23:30:00Z'
    assert status['dbt']['passed'] == 3 and status['dbt']['failed'] == 1
    assert status['dbt']['not_passing'] == ['check_2']
    assert status['quarantine'] == {'records_24h': 0, 'reasons_24h': []}
    assert status['today']['settlement_date'] == '2026-12-09'
    assert status['today']['expected_periods'] == 48
    assert status['right_now'] is None  # gold not built in this test
    assert 'Elexon Limited copyright and database right 2026' in status['attribution'][0]['text']
    json.dumps(status)  # everything is JSON-ready

    write_site(tmp_path / 'site', status)
    assert (tmp_path / 'site' / 'index.html').read_text().startswith('<!DOCTYPE html>')
    assert json.loads((tmp_path / 'site' / 'status.json').read_text()) == status


def test_revisions_are_counted(db_conn, tmp_path):
    settings = Settings(data_dir=tmp_path)
    original = FIXTURES / 'fuelhh_2026-12-09.json'
    payload = json.loads(original.read_text())
    payload['data'][0]['generation'] += 10
    payload['data'][1]['generation'] += 10
    revised = tmp_path / 'revised.json'
    revised.write_text(json.dumps(payload))
    replay(settings, 'fuelhh', [original], conn=db_conn, fetched_at=T1)
    replay(settings, 'fuelhh', [revised], conn=db_conn, fetched_at=T2)

    fuel = next(s for s in build_status(db_conn, now=NOW)['sources'] if s['name'] == 'fuelhh')
    assert fuel['revised_7d'] == 2


def test_a_run_that_has_not_finished_is_reported(db_conn, tmp_path):
    db_conn.execute(
        "INSERT INTO ops.pipeline_runs (trigger, status) VALUES ('schedule', 'running')"
    )
    status = build_status(db_conn, now=NOW)
    assert status['last_run']['status'] == 'running'
    assert status['verdict'] == {
        'state': 'fail',
        'heading': 'The last run has not finished.',
        'details': [
            'It may have been cancelled or lost its connection. '
            'The next hourly run starts fresh.'
        ],
    }


def test_quarantine_counts_distinct_records_seen_in_24h(db_conn):
    batch = db_conn.execute(
        "INSERT INTO ops.pipeline_runs (trigger) VALUES ('manual') RETURNING run_id"
    ).fetchone()[0]
    batch = db_conn.execute(
        "INSERT INTO ops.ingest_batches (run_id, source) VALUES (%s, 'fuelhh') RETURNING batch_id",
        (batch,),
    ).fetchone()[0]
    for n, reason in enumerate(('old and gone', 'old but seen again', 'new')):
        db_conn.execute(
            'INSERT INTO ops.quarantine (batch_id, source, reason, record) '
            "VALUES (%s, 'fuelhh', %s, %s::jsonb)",
            (batch, reason, f'{{"n": {n}}}'),
        )
    db_conn.execute(
        "UPDATE ops.quarantine SET quarantined_at = now() - interval '2 days', "
        "last_seen_at = now() - interval '2 days' WHERE reason = 'old and gone'"
    )
    db_conn.execute(
        "UPDATE ops.quarantine SET quarantined_at = now() - interval '2 days', seen_count = 190 "
        "WHERE reason = 'old but seen again'"
    )

    # The times above are relative to the database's clock, so "now" must be the real now.
    quarantine = build_status(db_conn)['quarantine']

    assert quarantine['records_24h'] == 2
    assert {r['reason'] for r in quarantine['reasons_24h']} == {'old but seen again', 'new'}


# ------------------------------------------------------------------ freshness

HOUR = timedelta(hours=1)
SECOND = timedelta(seconds=1)


@pytest.mark.parametrize(
    ('name', 'age', 'expected'),
    [
        ('fuelhh', 2 * HOUR, 'fresh'),            # exactly the warn limit: not over it
        ('fuelhh', 2 * HOUR + SECOND, 'late'),
        ('fuelhh', 6 * HOUR, 'late'),             # exactly the error limit: not over it
        ('fuelhh', 6 * HOUR + SECOND, 'stale'),
        ('windfor', 7 * HOUR, 'late'),
        ('windfor', 12 * HOUR + SECOND, 'stale'),
        ('freq', None, 'stale'),                  # nothing loaded yet
        # Carbon only warns (NESO's beta service can pause for days): never stale.
        ('carbon_regional', 2 * HOUR, 'fresh'),
        ('carbon_regional', 2 * HOUR + SECOND, 'late'),
        ('carbon_regional', 4 * 24 * HOUR, 'late'),
        ('carbon_regional', None, 'late'),
    ],
)
def test_freshness(name, age, expected):
    last = None if age is None else NOW - age
    assert freshness(name, last, NOW) == expected


def test_freshness_limits_match_dbt_sources_yml():
    document = yaml.safe_load((REPO_ROOT / 'dbt' / 'models' / 'sources.yml').read_text())
    bronze = next(s for s in document['sources'] if s['name'] == 'bronze')

    def limits(config):
        found = config['freshness']
        assert found['warn_after']['period'] == 'hour'
        if 'error_after' not in found:  # warn only
            return found['warn_after']['count'], None
        assert found['error_after']['period'] == 'hour'
        return found['warn_after']['count'], found['error_after']['count']

    # No source-wide freshness: dbt would keep its error_after for every table,
    # even one that sets it to null, so a warn-only table could not opt out.
    assert 'freshness' not in bronze['config']
    assert bronze['config']['loaded_at_field'] == 'ingested_at'  # what the page's "new rows" uses
    for table in bronze['tables']:
        assert table.get('config', {}).get('loaded_at_field', 'ingested_at') == 'ingested_at'
    from_dbt = {table['name']: limits(table['config']) for table in bronze['tables']}
    ours = {SOURCES[name][0]: FRESHNESS_HOURS[name] for name in SOURCES}
    assert set(ours) == set(from_dbt)  # every bronze table is covered
    assert ours == from_dbt


def test_build_status_marks_each_source(db_conn, tmp_path):
    settings = Settings(data_dir=tmp_path)
    files = {
        'fuelhh': 'fuelhh_2026-12-09.json',
        'demand': 'demand_2026-12-09.json',
        'windfor': 'windfor_2026-12-12T00_12.json',
        'freq': 'freq_2026-12-12T00_01.json',
    }
    for name, fixture in files.items():
        replay(settings, name, [FIXTURES / fixture], conn=db_conn, fetched_at=T1)
    hours_ago = {'fuelhh': 1, 'demand': 3, 'windfor': 7, 'freq': 7}
    for name, hours in hours_ago.items():
        db_conn.execute(
            f"UPDATE bronze.{SOURCES[name][0]} SET ingested_at = now() - interval '{hours} hours'"
        )

    sources = {s['name']: s for s in build_status(db_conn, now=datetime.now(UTC))['sources']}

    assert {n: s['freshness'] for n, s in sources.items()} == {
        'fuelhh': 'fresh', 'demand': 'late', 'windfor': 'late', 'freq': 'stale',
        'carbon_regional': 'late',  # no rows at all, but this source only warns
    }
    windfor = sources['windfor']
    assert (windfor['warn_after_hours'], windfor['error_after_hours']) == (6, 12)
    assert sources['fuelhh']['label'] == 'Generation by fuel type'
    assert sources['fuelhh']['about'] == 'Elexon FUELHH'


# ----------------------------------------------------------- problems and verdict


@pytest.mark.parametrize(
    ('message', 'expected'),
    [
        ('fuelhh [api_error]: FetchError: HTTP 500',
         [('fuelhh', 'api_error')]),
        ('fuelhh [api_error]: 2 of 4 windows failed; first: FetchError: x; '
         'carbon_regional [database]: OperationalError: y',
         [('fuelhh', 'api_error'), ('carbon_regional', 'database')]),
        ('evil [api_error]: x; fuelhh [nonsense]: y; freq [storage]: z; freq [storage]: again',
         [('freq', 'storage')]),
        ('could not reach db.example.test', [('run', 'other')]),   # a row from before V005
        ('evil [api_error]: x', [('run', 'other')]),               # nothing known in it
        (None, []),
    ],
)
def test_problems(message, expected):
    assert problems(message) == [{'part': p, 'category': c} for p, c in expected]


LABELS = {name: label for name, (label, _) in SOURCE_LABELS.items()}


def make_status(**changes):
    """A healthy status. Every rule of the verdict starts from this."""
    status = {
        'generated_at': '2026-12-09T19:05:00Z',
        'last_run': {'status': 'success', 'started_at': '2026-12-09T19:00:00Z', 'problems': []},
        'sources': [
            {'name': name, 'label': LABELS[name], 'freshness': 'fresh',
             'last_new_rows_at': '2026-12-09T19:01:00Z',
             'warn_after_hours': FRESHNESS_HOURS[name][0],
             'error_after_hours': FRESHNESS_HOURS[name][1]}
            for name in SOURCES
        ],
        'dbt': {'ran_at': '2026-12-09T19:04:00Z', 'passed': 40, 'warned': 0, 'failed': 0,
                'errored': 0, 'skipped': 0, 'models_errored': 0, 'models_failed': [],
                'models_skipped': 0},
    }
    status.update(changes)
    return status


def with_source(name, **changes):
    status = make_status()
    next(s for s in status['sources'] if s['name'] == name).update(changes)
    return status


def with_run(**changes):
    status = make_status()
    status['last_run'].update(changes)
    return status


def with_dbt(**changes):
    status = make_status()
    status['dbt'].update(changes)
    return status


def both(first, second):
    """Two faults at once: later keys win, sources and dbt are merged."""
    merged = make_status()
    for status in (first, second):
        for key in ('sources', 'dbt'):
            if status[key] != make_status()[key]:
                merged[key] = status[key]
        if status['last_run'] != make_status()['last_run']:
            merged['last_run'] = status['last_run']
    return merged


STALE_FREQ = with_source('freq', freshness='stale')
TESTS_FAIL = with_dbt(failed=1)
FAILED_RUN = with_run(
    status='failed', problems=[{'part': 'carbon_regional', 'category': 'api_error'}]
)
DEMAND_STALE = 'Demand outturn: no new rows for more than 6 hours.'

VERDICTS = [
    ('1 no run yet', make_status(last_run=None),
     'warn', 'No runs recorded yet.', []),
    ('2 still running', with_run(status='running'),
     'fail', 'The last run has not finished.',
     ['It may have been cancelled or lost its connection. The next hourly run starts fresh.']),
    ('3 failed run, one problem', FAILED_RUN,
     'fail', 'The last run failed.',
     ['Regional carbon intensity: the data service did not answer, or answered with an error.']),
    ('3 failed run, run-level and forced',
     with_run(status='failed', problems=[{'part': 'run', 'category': 'interrupted'},
                                         {'part': 'forced', 'category': 'other'}]),
     'fail', 'The last run failed.',
     ['The run: the run was stopped before it finished.',
      'This failure was made on purpose, to test the alert.']),
    ('4 stale source', with_source('demand', freshness='stale'),
     'fail', 'Some data has stopped arriving.', [DEMAND_STALE]),
    ('4 source without rows', with_source('freq', freshness='stale', last_new_rows_at=None),
     'fail', 'Some data has stopped arriving.', ['Grid frequency: no rows loaded yet.']),
    ('5 one model not built', with_dbt(models_errored=1, models_failed=['silver_demand']),
     'fail', 'Data loaded, but 1 model could not be built.',
     ['Not built: silver_demand. Tests that depend on them did not run.']),
    ('5 two models not built', with_dbt(models_errored=2, models_failed=['a', 'b']),
     'fail', 'Data loaded, but 2 models could not be built.',
     ['Not built: a, b. Tests that depend on them did not run.']),
    ('6 one test failed', with_dbt(failed=1),
     'fail', 'Data loaded, but 1 data test failed.', []),
    ('6 tests failed and errored', with_dbt(failed=2, errored=1),
     'fail', 'Data loaded, but 3 data tests failed.', []),
    ('7 no dbt results', make_status(dbt=None),
     'warn', 'Data loaded, but the data models were not rebuilt after the last run.',
     ['No data test results are recorded yet.']),
    ('7 dbt older than the run', with_dbt(ran_at='2026-12-09T18:04:00Z'),
     'warn', 'Data loaded, but the data models were not rebuilt after the last run.',
     ['The data test results below are from an earlier run.']),
    ('8 late source', with_source('windfor', freshness='late'),
     'warn', 'Running, but some data is late.',
     ['Wind forecasts: no new rows for more than 6 hours (an alert after 12).']),
    ('8 late warn-only source', with_source('carbon_regional', freshness='late'),
     'warn', 'Running, but some data is late.',
     ['Regional carbon intensity: no new rows for more than 2 hours. '
      "This source only warns: NESO's beta service sometimes pauses."]),
    ('8 warn-only source without rows',
     with_source('carbon_regional', freshness='late', last_new_rows_at=None),
     'warn', 'Running, but some data is late.',
     ['Regional carbon intensity: no rows loaded yet. '
      "This source only warns: NESO's beta service sometimes pauses."]),
    ('9 one warning', with_dbt(warned=1),
     'warn', 'Running, with 1 data test warning.', []),
    ('9 two warnings', with_dbt(warned=2),
     'warn', 'Running, with 2 data test warnings.', []),
    ('10 all well', make_status(),
     'ok', 'Running normally. The data is up to date.', []),
    # The first rule that matches wins.
    ('order: failed run beats stale', both(FAILED_RUN, STALE_FREQ),
     'fail', 'The last run failed.', None),
    ('order: stale beats failed tests', both(STALE_FREQ, TESTS_FAIL),
     'fail', 'Some data has stopped arriving.', None),
    ('order: model error beats failed test',
     with_dbt(failed=1, models_errored=1, models_failed=['m']),
     'fail', 'Data loaded, but 1 model could not be built.', None),
    ('order: late beats warnings',
     both(with_source('freq', freshness='late'), with_dbt(warned=3)),
     'warn', 'Running, but some data is late.', None),
    ('order: failed tests beat old dbt', with_dbt(failed=1, ran_at='2026-12-09T18:04:00Z'),
     'fail', 'Data loaded, but 1 data test failed.', None),
    ('order: old dbt beats late', both(with_dbt(ran_at='2026-12-09T18:04:00Z'),
                                     with_source('freq', freshness='late')),
     'warn', 'Data loaded, but the data models were not rebuilt after the last run.', None),
]


@pytest.mark.parametrize(
    ('status', 'state', 'heading', 'details'),
    [pytest.param(*case[1:], id=case[0]) for case in VERDICTS],
)
def test_verdict(status, state, heading, details):
    result = verdict(status)
    assert (result['state'], result['heading']) == (state, heading)
    if details is not None:
        assert result['details'] == details


def test_a_test_that_errored_is_a_failed_test_in_the_verdict():
    # `errored` is its own count, so a rule that only reads `failed` would say "normal".
    result = verdict(with_dbt(errored=2))
    assert (result['state'], result['heading']) == ('fail', 'Data loaded, but 2 data tests failed.')
    result = verdict(with_dbt(failed=1, errored=1))
    assert result['heading'] == 'Data loaded, but 2 data tests failed.'


def test_dbt_results_written_at_the_start_of_the_run_are_not_old():
    # Rule 7 is "older than the run", strictly: the same second is not older.
    started = make_status()['last_run']['started_at']
    result = verdict(with_dbt(ran_at=started))
    assert result['state'] == 'ok'
    result = verdict(with_dbt(ran_at='2026-12-09T18:59:59Z'))
    assert result['state'] == 'warn'


def test_a_run_that_has_run_for_hours_is_still_reported_as_not_finished():
    # The verdict has no clock: a `running` row from 5 hours ago says the same as one from
    # a minute ago (the page's own "no update for N hours" rule covers a stale page).
    status = with_run(status='running', started_at='2026-12-09T14:00:00Z')
    result = verdict(status)
    assert (result['state'], result['heading']) == ('fail', 'The last run has not finished.')


# ------------------------------------------------------------------ database size


def test_database_size_and_largest_tables(db_conn, tmp_path):
    replay(Settings(data_dir=tmp_path), 'fuelhh', [FIXTURES / 'fuelhh_2026-12-09.json'],
           conn=db_conn, fetched_at=T1)

    database = build_status(db_conn, now=NOW)['database']

    assert database['size_bytes'] > 0
    tables = database['largest_tables']
    assert 1 <= len(tables) <= 5
    assert tables[0]['name'] == 'bronze.elexon_fuelhh'
    sizes = [t['size_bytes'] for t in tables]
    assert sizes == sorted(sizes, reverse=True) and all(size > 0 for size in sizes)
    assert not any(t['name'].startswith(('pg_catalog.', 'information_schema.')) for t in tables)


def test_write_site_status_json_wins_over_a_file_in_the_page_folder(tmp_path, monkeypatch):
    # A stray status.json in the page folder (a sample kept for a local preview) must not
    # replace the real one: the folder is copied first, status.json is written last.
    page = tmp_path / 'page'
    page.mkdir()
    (page / 'index.html').write_text('<html></html>', encoding='utf-8')
    (page / 'status.json').write_text('{"sample": true}', encoding='utf-8')
    monkeypatch.setattr('gridpipe.status.PAGE_DIR', page)
    out = tmp_path / 'site'
    write_site(out, {'verdict': {'state': 'ok'}})
    assert json.loads((out / 'status.json').read_text(encoding='utf-8')) == {
        'verdict': {'state': 'ok'}
    }
    assert (out / 'index.html').is_file()


def test_database_line_is_readable():
    database = {
        'size_bytes': int(1.2 * 1024**3),
        'largest_tables': [
            {'name': 'bronze.elexon_freq', 'size_bytes': int(812.4 * 1024**2)},
            {'name': 'ops.quarantine', 'size_bytes': 48 * 1024},
        ],
    }
    assert format_database(database) == (
        'database 1.2 GB; largest: bronze.elexon_freq 812.4 MB, ops.quarantine 48.0 kB'
    )


# ------------------------------------------------- a failed dashboard export (PR 4)

EXPORT_LINE = 'Dashboard data was not updated ({}).'


def with_export_failure(status, category='timeout'):
    status['dashboard_export'] = {'ok': False, 'category': category}
    return status


def test_an_export_failure_lifts_ok_to_warn_with_the_line():
    result = verdict(with_export_failure(make_status()))
    assert result['state'] == 'warn'
    assert result['heading'] == 'Running, but the dashboard data was not updated.'
    assert result['details'] == [EXPORT_LINE.format('timeout')]


@pytest.mark.parametrize('status', [
    pytest.param(with_run(status='failed', problems=[{'part': 'run', 'category': 'other'}]),
                 id='failed run'),
    pytest.param(with_source('freq', freshness='stale', last_new_rows_at='2026-12-01T00:00:00Z'),
                 id='stale source'),
    pytest.param(with_source('freq', freshness='late'), id='late source'),
])
def test_an_export_failure_keeps_a_worse_state_and_adds_the_line(status):
    before = verdict(status)
    after = verdict(with_export_failure(status, 'database'))
    assert (after['state'], after['heading']) == (before['state'], before['heading'])
    assert after['details'] == [*before['details'], EXPORT_LINE.format('database')]


def test_an_export_failure_with_an_unknown_category_says_other():
    # a made-up category that looks like a secret: it must never reach the page
    odd = 'password=' + secrets.token_urlsafe(12)
    result = verdict(with_export_failure(make_status(), odd))
    assert odd not in str(result)
    assert result['details'] == [EXPORT_LINE.format('other')]


def test_an_export_that_worked_changes_nothing():
    plain = verdict(make_status())
    assert verdict(make_status(dashboard_export={'ok': True})) == plain
