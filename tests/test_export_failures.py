"""The dashboard export when things are wrong: no tables, NaN, a slow query, a read-only session."""
import json
from datetime import UTC, datetime

import psycopg
import pytest

from gridpipe import export
from tests.helpers import GOLD_TABLES, create_empty_gold

NOW = datetime(2026, 12, 14, 12, 0, tzinfo=UTC)
DATA_FILES = (
    'daily_summary.json', 'wind_forecast_error_daily.json', 'carbon_regional_daily.json',
    'halfhourly_90d.json', 'frequency_halfhourly_90d.json',
)


def test_a_database_without_gold_gives_empty_tables_marked_missing(db_conn):
    files = export.build_export(db_conn, NOW)

    assert set(files) == {'meta.json', *DATA_FILES}
    for name in DATA_FILES:
        assert files[name]['rows'] == [], name
    meta = files['meta.json']
    assert all(entry['missing'] is True and entry['rows'] == 0 for entry in meta['files'])
    assert meta['days'] == {
        'first': None, 'last_finished': None,
        'today': {'date': '2026-12-14', 'periods_present': 0, 'periods_expected': 48},
        'incomplete': [], 'missing': []}
    assert meta['regions'] == []
    assert meta['export_error'] is None


def test_dropping_the_gold_schema_after_it_existed_does_not_crash(db_conn):
    create_empty_gold(db_conn)
    assert not any(e['missing'] for e in export.build_export(db_conn, NOW)['meta.json']['files'])
    db_conn.execute('DROP SCHEMA gold CASCADE')
    files = export.build_export(db_conn, NOW)
    assert all(e['missing'] for e in files['meta.json']['files'])


def test_one_missing_table_only_marks_that_file(db_conn):
    create_empty_gold(
        db_conn, only=tuple(t for t in GOLD_TABLES if t != 'gold_frequency_halfhourly'))
    files = export.build_export(db_conn, NOW)['meta.json']['files']
    listed = {e['name']: e['missing'] for e in files}
    assert listed.pop('frequency_halfhourly_90d.json') is True
    assert not any(listed.values())


def test_nan_becomes_null(db_conn):
    create_empty_gold(db_conn)
    db_conn.execute(
        "INSERT INTO gold.gold_daily_summary VALUES "
        "('2026-12-13', 48, 48, true, 'NaN', 'Infinity', 45.5, 30000, 20000, '-Infinity', 3)"
    )
    files = export.build_export(db_conn, NOW)
    assert files['daily_summary.json']['rows'] == [
        ['2026-12-13', 48, 48, True, None, None, 45.5, 30000, 20000, None, 3]]
    text = export.serialise(files)['daily_summary.json']
    assert 'NaN' not in text and 'Infinity' not in text
    assert json.loads(text)['rows'][0][4] is None


def test_values_become_plain_json(db_conn):
    create_empty_gold(db_conn)
    db_conn.execute(
        "INSERT INTO gold.gold_daily_summary VALUES "
        "('2026-12-13', 48, 48, true, 612345, 41.0, 45.5, 30000, 20000, 120.5, 0)"
    )
    row = export.build_export(db_conn, NOW)['daily_summary.json']['rows'][0]
    assert row[4] == 612345 and isinstance(row[4], int)  # a whole numeric is an integer
    assert row[5] == 41.0 and isinstance(row[5], float)


def test_the_export_is_one_read_only_repeatable_read_transaction(db_conn, monkeypatch):
    create_empty_gold(db_conn)
    # The regions query returns 3 columns; here it reports the transaction's own settings.
    monkeypatch.setitem(
        export.QUERIES, 'regions',
        "SELECT current_setting('transaction_read_only'), "
        "current_setting('transaction_isolation'), current_setting('statement_timeout')")

    regions = export.build_export(db_conn, NOW)['meta.json']['regions']

    assert regions == [{'id': 'on', 'name': 'repeatable read', 'is_aggregate': '1min'}]
    assert db_conn.info.transaction_status == psycopg.pq.TransactionStatus.IDLE


def test_a_slow_query_becomes_a_timeout_error(db_conn, monkeypatch):
    create_empty_gold(db_conn)
    monkeypatch.setattr(export, 'STATEMENT_TIMEOUT', '100ms')
    monkeypatch.setitem(
        export.QUERIES, 'daily_summary', 'SELECT pg_sleep(5) WHERE %(first_day)s IS NOT NULL')

    with pytest.raises(psycopg.errors.QueryCanceled) as caught:
        export.build_export(db_conn, NOW)

    assert export.category(caught.value) == 'timeout'
    assert db_conn.info.transaction_status == psycopg.pq.TransactionStatus.IDLE  # rolled back


@pytest.mark.parametrize(('error', 'expected'), [
    (psycopg.errors.QueryCanceled('x'), 'timeout'),
    (psycopg.OperationalError('x'), 'database'),
    (psycopg.errors.UndefinedColumn('x'), 'database'),
    (OSError('disk full'), 'io'),
    (KeyError('x'), 'other'),
    (ValueError('x'), 'other'),
])
def test_error_categories(error, expected):
    assert export.category(error) == expected


def test_error_files_hold_only_the_category(db_conn):
    files = export.error_files('timeout', NOW)
    assert set(files) == {'meta.json'}
    meta = files['meta.json']
    assert meta['export_error'] == 'timeout'
    assert meta['files'] == [] and meta['generated_at'] == '2026-12-14T12:00:00Z'
    assert any('not endorsed' in a['text'] for a in meta['attribution'])
    assert export.error_files('rubbish text', NOW)['meta.json']['export_error'] == 'other'


def test_write_files_writes_compact_json(tmp_path):
    export.write_files(tmp_path / 'data', {'a.json': {'x': [1, None]}})
    assert (tmp_path / 'data' / 'a.json').read_text(encoding='utf-8') == '{"x":[1,null]}\n'


def test_export_picks_the_right_credits_from_status_attribution():
    # export.py chooses credits by position in status.attribution(); keep the two in step.
    from gridpipe.status import attribution

    credits = attribution(2026)
    assert credits[0]['text'].startswith('Contains BMRS data')
    assert credits[1]['licence'] == 'CC BY 4.0' and 'Changes were made' in credits[1]['text']
    assert credits[2]['licence'] == 'NESO Open Data Licence'
    assert credits[3]['text'] == 'This is an independent project, not endorsed by Elexon or NESO.'


def test_float_and_decimal_nan_and_infinity_become_null():
    # The database gives Decimal for numeric and float for double precision: both must be safe.
    from decimal import Decimal

    for bad in (float('nan'), float('inf'), float('-inf'),
                Decimal('NaN'), Decimal('Infinity'), Decimal('-Infinity')):
        assert export._value(bad) is None, bad
    assert export._value(1.5) == 1.5 and export._value(0.0) == 0.0
    assert export._value(Decimal('2.50')) == 2.5 and export._value(Decimal('3')) == 3


def test_meta_days_missing_never_lists_today_and_incomplete_never_lists_today(db_conn):
    # Today (14 Dec) has no daily row yet: it is "today, 0 periods", not a missing day.
    create_empty_gold(db_conn)
    for day, complete in (('2026-12-11', 'true'), ('2026-12-13', 'false')):
        db_conn.execute(
            'INSERT INTO gold.gold_daily_summary VALUES '
            f"('{day}', 48, 48, {complete}, 612345, 41.0, 45.5, 30000, 20000, 120.5, 0)")
    days = export.build_export(db_conn, NOW)['meta.json']['days']
    assert days['missing'] == ['2026-12-12']
    assert days['today'] == {'date': '2026-12-14', 'periods_present': 0, 'periods_expected': 48}
    assert [d['date'] for d in days['incomplete']] == ['2026-12-13']
    assert days['last_finished'] == '2026-12-13'
    # And once today has a part-day row, it is still neither missing nor incomplete.
    db_conn.execute(
        "INSERT INTO gold.gold_daily_summary VALUES "
        "('2026-12-14', 20, 48, false, 1000, 41.0, 45.5, 30000, 20000, 120.5, 0)")
    days = export.build_export(db_conn, NOW)['meta.json']['days']
    assert days['missing'] == ['2026-12-12']
    assert [d['date'] for d in days['incomplete']] == ['2026-12-13']
    assert days['today']['periods_present'] == 20
