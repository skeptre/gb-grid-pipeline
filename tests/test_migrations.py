import shutil
from datetime import UTC, datetime

import psycopg
import pytest

from gridpipe.db import MIGRATIONS_DIR, MigrationError, apply_migrations
from gridpipe.ingest import start_run
from gridpipe.load import load_batch
from gridpipe.sources import SOURCES
from tests.conftest import REPO_ROOT, fixture_json


def migrations_up_to(tmp_path, version: int):
    """A copy of the migrations folder that stops at `version`."""
    folder = tmp_path / f'migrations_to_v{version}'
    if folder.exists():
        return folder
    shutil.copytree(MIGRATIONS_DIR, folder)
    for path in folder.glob('V*.sql'):
        if int(path.name[1:4]) > version:
            path.unlink()
    return folder


def test_applies_all_then_nothing(clean_db):
    first = apply_migrations(clean_db)
    assert first == sorted(first) and first[:2] == [1, 2]
    assert apply_migrations(clean_db) == []
    tables = {
        row[0]
        for row in clean_db.execute(
            "SELECT table_schema || '.' || table_name FROM information_schema.tables "
            "WHERE table_schema IN ('ops', 'bronze')"
        )
    }
    assert {'ops.pipeline_runs', 'ops.quarantine', 'bronze.elexon_fuelhh'} <= tables


def test_changed_file_raises(clean_db, tmp_path):
    folder = tmp_path / 'migrations'
    shutil.copytree(MIGRATIONS_DIR, folder)
    apply_migrations(clean_db, folder)
    with open(folder / 'V001__ops.sql', 'a', encoding='utf-8') as fh:
        fh.write('\n-- edited after it was applied\n')
    with pytest.raises(MigrationError, match='changed'):
        apply_migrations(clean_db, folder)


def test_badly_named_file_raises(clean_db, tmp_path):
    (tmp_path / 'add_table.sql').write_text('SELECT 1;', encoding='utf-8')
    with pytest.raises(MigrationError, match='V<NNN>'):
        apply_migrations(clean_db, tmp_path)


OLD_BRONZE_CONSTRAINTS = {
    'bronze.elexon_fuelhh': 'elexon_fuelhh_settlement_date_settlement_period_fuel_type_r_key',
    'bronze.elexon_demand': 'elexon_demand_settlement_date_settlement_period_record_hash_key',
    'bronze.elexon_windfor': 'elexon_windfor_publish_time_start_time_record_hash_key',
    'bronze.elexon_freq': 'elexon_freq_measurement_time_record_hash_key',
    'bronze.carbon_regional': 'carbon_regional_region_id_period_start_record_hash_key',
}


def _unique_constraints(conn) -> dict[str, set[str]]:
    rows = conn.execute(
        "SELECT conrelid::regclass::text, conname FROM pg_constraint "
        "WHERE contype = 'u' AND connamespace = 'bronze'::regnamespace"
    ).fetchall()
    found: dict[str, set[str]] = {}
    for table, name in rows:
        found.setdefault(table, set()).add(name)
    return found


def test_old_unique_constraints_have_the_names_v004_expects(clean_db, tmp_path):
    apply_migrations(clean_db, migrations_up_to(tmp_path, 3))
    assert _unique_constraints(clean_db) == {t: {n} for t, n in OLD_BRONZE_CONSTRAINTS.items()}


def test_v004_gives_old_rows_a_fetch_time(clean_db, tmp_path):
    folder = migrations_up_to(tmp_path, 3)
    assert apply_migrations(clean_db, folder) == [1, 2, 3]

    created = datetime(2026, 12, 14, 9, 30, tzinfo=UTC)
    run_id = clean_db.execute(
        "INSERT INTO ops.pipeline_runs (trigger) VALUES ('manual') RETURNING run_id"
    ).fetchone()[0]
    raw_keys = {
        1: 'fuelhh/2026/12/09/010203_20261208T0100Z_20261209T0117Z.json.gz',  # shows a time
        2: '/tmp/fuelhh_2026-12-09.json',  # a plain file
        3: 'fuelhh/2026/02/30/250000_20260229T0000Z_20260301T0000Z.json.gz',  # impossible date
        4: None,  # no raw key at all
    }
    for period, raw_key in raw_keys.items():
        batch_id = clean_db.execute(
            "INSERT INTO ops.ingest_batches (run_id, source, raw_key, created_at) "
            "VALUES (%s, 'fuelhh', %s, %s) RETURNING batch_id",
            (run_id, raw_key, created),
        ).fetchone()[0]
        clean_db.execute(
            "INSERT INTO bronze.elexon_fuelhh (batch_id, record_hash, settlement_date, "
            "settlement_period, fuel_type, generation_mw, start_time) "
            "VALUES (%s, %s, '2026-12-09', %s, 'WIND', 1000, '2026-12-09T00:00Z')",
            (batch_id, bytes([period]), period),
        )

    assert apply_migrations(clean_db, folder) == []  # nothing new in the copy
    folder = migrations_up_to(tmp_path, 4)
    assert apply_migrations(clean_db, folder) == [4]

    fetched = dict(
        clean_db.execute(
            'SELECT settlement_period, fetched_at FROM bronze.elexon_fuelhh'
        ).fetchall()
    )
    assert fetched == {
        1: datetime(2026, 12, 9, 1, 2, 3, tzinfo=UTC),
        2: created,
        3: created,
        4: created,
    }
    nullable = clean_db.execute(
        "SELECT is_nullable FROM information_schema.columns "
        "WHERE table_schema = 'bronze' AND column_name = 'fetched_at' "
        "ORDER BY table_name"
    ).fetchall()
    assert nullable == [('NO',)] * 5
    assert _unique_constraints(clean_db) == {
        f'bronze.{name}': {f'{name}_version_key'}
        for name in ('elexon_fuelhh', 'elexon_demand', 'elexon_windfor', 'elexon_freq',
                     'carbon_regional')
    }


# ------------------------------------------------------------------ the undo script

UNDO_V004 = REPO_ROOT / 'scripts' / 'undo_v004.sql'
FUELHH = SOURCES['fuelhh']


def load_wind(conn, generation: int, hour: int) -> None:
    """Load one WIND record with this value, fetched at `hour` o'clock on 9 Dec."""
    payload = fixture_json('fuelhh_2026-12-09.json')
    record = next(r for r in payload['data'] if r['fuelType'] == 'WIND')
    parsed = FUELHH.parse({'data': [dict(record, generation=generation)]})
    load_batch(
        conn, FUELHH, start_run(conn, 'manual'), None, 'k', 'sha', 200, parsed,
        fetched_at=datetime(2026, 12, 9, hour, 0, tzinfo=UTC),
    )


def test_undo_v004_restores_the_old_schema(clean_db, tmp_path):
    apply_migrations(clean_db, migrations_up_to(tmp_path, 4))
    db_conn = clean_db
    load_wind(db_conn, 100, 1)  # A
    load_wind(db_conn, 200, 2)  # B
    load_wind(db_conn, 100, 3)  # A comes back
    assert db_conn.execute('SELECT count(*) FROM bronze.elexon_fuelhh').fetchone()[0] == 3

    db_conn.execute(UNDO_V004.read_text(encoding='utf-8'))

    # The old schema is back: no fetched_at, the old constraint names, no version 4.
    columns = db_conn.execute(
        "SELECT count(*) FROM information_schema.columns "
        "WHERE table_schema = 'bronze' AND column_name = 'fetched_at'"
    ).fetchone()[0]
    assert columns == 0
    assert _unique_constraints(db_conn) == {t: {n} for t, n in OLD_BRONZE_CONSTRAINTS.items()}
    assert db_conn.execute(
        'SELECT max(version) FROM ops.schema_migrations'
    ).fetchone()[0] == 3

    # A@1, B@2, A@3 leaves ids 2 and 3: A is the newest by id, as the old code expects.
    assert db_conn.execute(
        'SELECT id, generation_mw FROM bronze.elexon_fuelhh ORDER BY id'
    ).fetchall() == [(2, 200), (3, 100)]
    removed = db_conn.execute(
        'SELECT source_table, (row_data->>\'id\')::int, (row_data->>\'generation_mw\')::int '
        'FROM ops.undo_v004_removed'
    ).fetchall()
    assert removed == [('bronze.elexon_fuelhh', 1, 100)]

    # The old loading statement works again: a known value adds nothing, a new one adds a row.
    old_insert = (
        'INSERT INTO bronze.elexon_fuelhh (batch_id, record_hash, settlement_date, '
        'settlement_period, fuel_type, generation_mw, start_time) '
        'SELECT batch_id, %s, settlement_date, settlement_period, fuel_type, 100, start_time '
        'FROM bronze.elexon_fuelhh WHERE id = 3 ON CONFLICT DO NOTHING'
    )
    known_hash = db_conn.execute(
        'SELECT record_hash FROM bronze.elexon_fuelhh WHERE id = 3'
    ).fetchone()[0]
    assert db_conn.execute(old_insert, (known_hash,)).rowcount == 0
    assert db_conn.execute(old_insert, (b'new value',)).rowcount == 1

    # It cannot be run twice.
    with pytest.raises(psycopg.errors.RaiseException, match='V004 is not applied'):
        db_conn.execute(UNDO_V004.read_text(encoding='utf-8'))


def test_undo_v004_refuses_when_a_newer_migration_exists(db_conn):
    assert db_conn.execute('SELECT max(version) FROM ops.schema_migrations').fetchone()[0] == 5
    with pytest.raises(psycopg.errors.RaiseException, match='newer than V004'):
        db_conn.execute(UNDO_V004.read_text(encoding='utf-8'))
    columns = db_conn.execute(
        "SELECT count(*) FROM information_schema.columns "
        "WHERE table_schema = 'bronze' AND column_name = 'fetched_at'"
    ).fetchone()[0]
    assert columns == 5  # nothing was changed


# ------------------------------------------------------------------ V005 and its undo

UNDO_V005 = REPO_ROOT / 'scripts' / 'undo_v005.sql'
T1 = datetime(2026, 12, 10, 1, 0, tzinfo=UTC)
T2 = datetime(2026, 12, 11, 1, 0, tzinfo=UTC)
T3 = datetime(2026, 12, 12, 1, 0, tzinfo=UTC)


def _batch(conn) -> int:
    run_id = conn.execute(
        "INSERT INTO ops.pipeline_runs (trigger) VALUES ('manual') RETURNING run_id"
    ).fetchone()[0]
    return conn.execute(
        "INSERT INTO ops.ingest_batches (run_id, source) VALUES (%s, 'fuelhh') "
        'RETURNING batch_id',
        (run_id,),
    ).fetchone()[0]


def _add_quarantine(conn, batch_id, source, reason, record_json, at) -> int:
    return conn.execute(
        'INSERT INTO ops.quarantine (batch_id, source, reason, record, quarantined_at) '
        'VALUES (%s, %s, %s, %s::jsonb, %s) RETURNING id',
        (batch_id, source, reason, record_json, at),
    ).fetchone()[0]


def test_v005_merges_repeated_quarantine_rows(clean_db, tmp_path):
    apply_migrations(clean_db, migrations_up_to(tmp_path, 4))
    b1, b2, b3, b4 = (_batch(clean_db) for _ in range(4))
    # The lowest id is NOT on the earliest time. The last copy has its keys in another order.
    first = _add_quarantine(clean_db, b1, 'fuelhh', 'bad fuel', '{"a": 1, "b": 2}', T2)
    _add_quarantine(clean_db, b2, 'fuelhh', 'bad fuel', '{"a": 1, "b": 2}', T1)
    _add_quarantine(clean_db, b3, 'fuelhh', 'bad fuel', '{"a": 1, "b": 2}', T3)
    _add_quarantine(clean_db, b4, 'fuelhh', 'bad fuel', '{"b": 2,   "a": 1}', T2)

    assert apply_migrations(clean_db) == [5]

    rows = clean_db.execute(
        'SELECT id, batch_id, quarantined_at, last_seen_at, seen_count FROM ops.quarantine'
    ).fetchall()
    assert rows == [(first, b1, T1, T3, 4)]


def test_v005_keeps_reasons_and_sources_apart(clean_db, tmp_path):
    apply_migrations(clean_db, migrations_up_to(tmp_path, 4))
    batch = _batch(clean_db)
    record = '{"a": 1}'
    _add_quarantine(clean_db, batch, 'fuelhh', 'bad fuel', record, T1)
    _add_quarantine(clean_db, batch, 'fuelhh', 'other reason', record, T1)
    _add_quarantine(clean_db, batch, 'demand', 'bad fuel', record, T1)
    _add_quarantine(clean_db, batch, 'fuelhh', 'bad fuel', '{"a": 2}', T1)

    apply_migrations(clean_db)

    totals = clean_db.execute('SELECT count(*), sum(seen_count) FROM ops.quarantine').fetchone()
    assert totals == (4, 4)


def _v005_columns(conn) -> set[str]:
    return {
        row[0]
        for row in conn.execute(
            "SELECT column_name FROM information_schema.columns "
            "WHERE table_schema = 'ops' AND table_name = 'quarantine'"
        )
    }


def test_undo_v005_restores_the_old_schema(db_conn):
    batch = _batch(db_conn)
    _add_quarantine(db_conn, batch, 'fuelhh', 'bad fuel', '{"a": 1}', T1)
    assert 'record_hash' in _v005_columns(db_conn)

    db_conn.execute(UNDO_V005.read_text(encoding='utf-8'))

    assert _v005_columns(db_conn) == {
        'id', 'batch_id', 'source', 'reason', 'record', 'quarantined_at'
    }
    assert db_conn.execute(
        "SELECT count(*) FROM pg_proc WHERE proname = 'quarantine_record_hash'"
    ).fetchone()[0] == 0
    assert db_conn.execute(
        "SELECT count(*) FROM pg_constraint WHERE conname = 'quarantine_record_key'"
    ).fetchone()[0] == 0
    assert db_conn.execute('SELECT max(version) FROM ops.schema_migrations').fetchone()[0] == 4
    assert db_conn.execute('SELECT count(*) FROM ops.quarantine').fetchone()[0] == 1
    # The old plain INSERT of a repeated record works again.
    for _ in range(2):
        db_conn.execute(
            'INSERT INTO ops.quarantine (batch_id, source, reason, record) '
            "VALUES (%s, 'fuelhh', 'bad fuel', '{\"a\": 1}')",
            (batch,),
        )
    assert db_conn.execute('SELECT count(*) FROM ops.quarantine').fetchone()[0] == 3
    # It cannot be run twice.
    with pytest.raises(psycopg.errors.RaiseException, match='V005 is not applied'):
        db_conn.execute(UNDO_V005.read_text(encoding='utf-8'))


@pytest.mark.parametrize('case', ['not_applied', 'newer_applied'])
def test_undo_v005_refuses(clean_db, tmp_path, case):
    if case == 'not_applied':
        apply_migrations(clean_db, migrations_up_to(tmp_path, 4))
        expected = 'V005 is not applied'
    else:
        apply_migrations(clean_db)
        clean_db.execute(
            "INSERT INTO ops.schema_migrations (version, name, checksum) VALUES (6, 'x', 'x')"
        )
        expected = 'newer than V005'
    with pytest.raises(psycopg.errors.RaiseException, match=expected):
        clean_db.execute(UNDO_V005.read_text(encoding='utf-8'))
    if case == 'newer_applied':
        assert 'record_hash' in _v005_columns(clean_db)  # nothing was changed
