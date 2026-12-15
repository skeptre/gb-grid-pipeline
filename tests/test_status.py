import json
from datetime import UTC, datetime, timedelta

import pytest
import yaml

from gridpipe.config import Settings
from gridpipe.dbt_results import record_dbt_results
from gridpipe.ingest import replay
from gridpipe.status import FRESHNESS_HOURS, SOURCES, build_status, freshness, write_site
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


def test_pass_rate_counts_tests_only(db_conn, tmp_path):
    record_dbt_results(db_conn, write_results(tmp_path, [
        {'unique_id': 'test.gb_grid.a', 'status': 'pass', 'failures': 0},
        {'unique_id': 'test.gb_grid.b', 'status': 'fail', 'failures': 1},
        {'unique_id': 'model.gb_grid.m1', 'status': 'success'},
        {'unique_id': 'model.gb_grid.m2', 'status': 'success'},
        {'unique_id': 'seed.gb_grid.s1', 'status': 'success'},
    ]))
    assert build_status(db_conn, now=NOW)['dbt']['pass_rate_7d'] == 50.0


def test_build_status_shape_and_counts(db_conn, tmp_path, monkeypatch):
    settings = Settings(data_dir=tmp_path)
    replay(
        settings, 'fuelhh', [FIXTURES / 'fuelhh_2026-12-09.json'], conn=db_conn, fetched_at=T1
    )
    db_conn.execute(
        'INSERT INTO ops.pipeline_runs '
        '(trigger, status, finished_at, rows_inserted, error_message) '
        "VALUES ('schedule', 'failed', now(), 5, 'could not reach db.example.test')"
    )
    record_dbt_results(db_conn, run_results(tmp_path))
    monkeypatch.setenv('PGHOST', 'db.example.test')

    status = build_status(db_conn, now=NOW)

    assert status['generated_at'] == '2026-12-09T19:05:00Z'
    assert status['last_run']['status'] == 'failed'
    # The server name never reaches the public page.
    assert 'db.example.test' not in status['last_run']['error_message']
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

    write_site(tmp_path / 'site', status)
    page = (tmp_path / 'site' / 'index.html').read_text(encoding='utf-8')
    assert page.count("run.status === 'running'") == 1
    assert 'The last run has not finished.' in page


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

    quarantine = build_status(db_conn, now=NOW)['quarantine']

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
        assert found['warn_after']['period'] == found['error_after']['period'] == 'hour'
        return found['warn_after']['count'], found['error_after']['count']

    default = limits(bronze['config'])
    from_dbt = {
        table['name']: (
            limits(table['config']) if 'freshness' in table.get('config', {}) else default
        )
        for table in bronze['tables']
    }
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
        'carbon_regional': 'stale',  # no rows at all
    }
    windfor = sources['windfor']
    assert (windfor['warn_after_hours'], windfor['error_after_hours']) == (6, 12)
    assert sources['fuelhh']['label'] == 'Generation by fuel type'
    assert sources['fuelhh']['about'] == 'Elexon FUELHH'
