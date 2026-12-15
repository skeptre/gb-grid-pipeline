"""V004 (bronze.fetched_at) and scripts/undo_v004.sql under stress: size guard,
odd raw keys, all-or-nothing behaviour, many versions, and a second cycle."""
import shutil
import subprocess
from datetime import UTC, date, datetime, timedelta

import psycopg
import pytest

from gridpipe.db import MIGRATIONS_DIR, apply_migrations
from gridpipe.ingest import start_run
from gridpipe.load import load_batch
from gridpipe.sources import SOURCES
from gridpipe.timeutil import period_start_utc, to_utc_z
from tests.conftest import REPO_ROOT, fixture_json
from tests.test_migrations import (
    OLD_BRONZE_CONSTRAINTS,
    UNDO_V004,
    _unique_constraints,
    migrations_up_to,
)

V004 = MIGRATIONS_DIR / 'V004__bronze_fetched_at.sql'
CREATED = datetime(2026, 12, 14, 9, 30, tzinfo=UTC)
BASE = datetime(2026, 12, 9, 0, 0, tzinfo=UTC)

# table -> (columns, values for one row; %s order: key part, hash, fetched_at come from the helper)
ROW_SQL = {
    'elexon_fuelhh': (
        'settlement_date, settlement_period, fuel_type, generation_mw, start_time',
        "'2026-12-09', {n}, 'WIND', 1000, '2026-12-09T00:00Z'",
    ),
    'elexon_demand': (
        'settlement_date, settlement_period, start_time',
        "'2026-12-09', {n}, '2026-12-09T00:00Z'",
    ),
    'elexon_windfor': (
        'publish_time, start_time, generation_mw',
        "'2026-12-08T12:00Z'::timestamptz + {n} * interval '1 hour', '2026-12-09T00:00Z', 5",
    ),
    'elexon_freq': (
        'measurement_time, frequency_hz',
        "'2026-12-09T00:00Z'::timestamptz + {n} * interval '15 seconds', 50.0",
    ),
    'carbon_regional': (
        'region_id, period_start, period_end, generation_mix, region_short_name',
        "{n}, '2026-12-09T00:00Z', '2026-12-09T00:30Z', '[]', 'x'",
    ),
}


def new_batch(conn, raw_key=None, created_at=CREATED) -> int:
    run_id = conn.execute(
        "INSERT INTO ops.pipeline_runs (trigger) VALUES ('manual') RETURNING run_id"
    ).fetchone()[0]
    return conn.execute(
        "INSERT INTO ops.ingest_batches (run_id, source, raw_key, created_at) "
        "VALUES (%s, 'x', %s, %s) RETURNING batch_id",
        (run_id, raw_key, created_at),
    ).fetchone()[0]


def add_row(conn, table, batch_id, n, hash_byte, fetched_at=None):
    """One bronze row. `n` picks the key; `fetched_at` is left out on the old schema."""
    columns, values = ROW_SQL[table]
    head = 'batch_id, record_hash, ' + ('fetched_at, ' if fetched_at else '') + columns
    mid = '%s, %s, ' + ('%s, ' if fetched_at else '')
    params = [batch_id, bytes([hash_byte])] + ([fetched_at] if fetched_at else [])
    conn.execute(
        f'INSERT INTO bronze.{table} ({head}) VALUES ({mid}{values.format(n=n)})', params
    )


def count_rows(conn, table):
    return conn.execute(f'SELECT count(*) FROM bronze.{table}').fetchone()[0]


def fetched_at_columns(conn) -> int:
    return conn.execute(
        "SELECT count(*) FROM information_schema.columns "
        "WHERE table_schema = 'bronze' AND column_name = 'fetched_at'"
    ).fetchone()[0]


def old_schema(conn, tmp_path):
    """V001-V003 applied from a copy of the migrations. Returns that folder."""
    folder = migrations_up_to(tmp_path, 3)
    assert apply_migrations(conn, folder) == [1, 2, 3]
    return folder


def run_psql(path):
    """The undo script exactly as an owner might run it: psql -f, no other flags."""
    return subprocess.run(
        ['psql', '-X', '-q', '-f', str(path)], capture_output=True, text=True, check=False
    )


@pytest.fixture
def db_conn(clean_db, tmp_path):
    """The schema as it was when V004 was the newest migration. (V005 has its own tests;
    the undo script for V004 refuses while V005 is applied.)"""
    apply_migrations(clean_db, migrations_up_to(tmp_path, 4))
    return clean_db


@pytest.fixture(autouse=True)
def _need_psql():
    if shutil.which('psql') is None:
        pytest.skip('psql is not installed')


# ----------------------------------------------------------- the size guard


def test_v004_refuses_a_large_bronze_without_confirmation(clean_db, tmp_path):
    folder = old_schema(clean_db, tmp_path)
    batch = new_batch(clean_db)
    for n in range(1, 4):
        add_row(clean_db, 'elexon_fuelhh', batch, n, n)
    clean_db.execute("SELECT set_config('gridpipe.v004_max_rows', '2', false)")
    shutil.copy(V004, folder)

    with pytest.raises(psycopg.errors.RaiseException) as caught:
        apply_migrations(clean_db, folder)

    message = str(caught.value)
    assert 'bronze is large (3 rows)' in message
    assert "PGOPTIONS='-c gridpipe.v004_confirm=yes'" in message
    assert 'uv run gridpipe --env-file .env.azure migrate' in message
    assert fetched_at_columns(clean_db) == 0  # nothing changed


def test_v004_runs_on_a_large_bronze_when_confirmed(clean_db, tmp_path):
    folder = old_schema(clean_db, tmp_path)
    batch = new_batch(clean_db)
    for n in range(1, 4):
        add_row(clean_db, 'elexon_fuelhh', batch, n, n)
    clean_db.execute("SELECT set_config('gridpipe.v004_max_rows', '2', false)")
    clean_db.execute("SELECT set_config('gridpipe.v004_confirm', 'yes', false)")
    shutil.copy(V004, folder)
    assert apply_migrations(clean_db, folder) == [4]
    assert fetched_at_columns(clean_db) == 5


def test_v004_runs_below_the_threshold_without_confirmation(clean_db, tmp_path):
    folder = old_schema(clean_db, tmp_path)
    batch = new_batch(clean_db)
    for n in range(1, 3):
        add_row(clean_db, 'elexon_fuelhh', batch, n, n)
    clean_db.execute("SELECT set_config('gridpipe.v004_max_rows', '2', false)")  # 2 rows: not above
    shutil.copy(V004, folder)
    assert apply_migrations(clean_db, folder) == [4]


def test_a_huge_max_rows_setting_does_not_switch_the_guard_off(clean_db, tmp_path):
    folder = old_schema(clean_db, tmp_path)
    batch = new_batch(clean_db)
    clean_db.execute(
        'INSERT INTO bronze.elexon_freq (batch_id, record_hash, measurement_time, frequency_hz) '
        "SELECT %s, sha256(convert_to(i::text, 'UTF8')), "
        "'2026-01-01T00:00Z'::timestamptz + i * interval '15 seconds', 50 "
        'FROM generate_series(1, 1500001) AS i',
        (batch,),
    )
    clean_db.execute("SELECT set_config('gridpipe.v004_max_rows', '99999999999', false)")
    shutil.copy(V004, folder)
    with pytest.raises(psycopg.errors.RaiseException, match='bronze is large'):
        apply_migrations(clean_db, folder)
    assert fetched_at_columns(clean_db) == 0


def test_v004_default_threshold_is_one_and_a_half_million():
    text = V004.read_text(encoding='utf-8')
    assert "'1500000'" in text and "gridpipe.v004_confirm" in text


# ------------------------------------------------- times in odd raw keys


def test_v004_falls_back_for_times_that_are_not_times_of_day(clean_db, tmp_path):
    folder = old_schema(clean_db, tmp_path)
    keys = {
        1: 'fuelhh/2026/12/09/240000_20261208T0100Z_20261209T0117Z.json.gz',  # hour 24
        2: 'fuelhh/2026/12/09/096000_20261208T0100Z_20261209T0117Z.json.gz',  # minute 60
        3: 'fuelhh/2026/12/09/010060_20261208T0100Z_20261209T0117Z.json.gz',  # second 60
        4: 'fuelhh/2026/12/09/235959_20261208T0100Z_20261209T0117Z.json.gz',  # fine
    }
    for n, key in keys.items():
        add_row(clean_db, 'elexon_fuelhh', new_batch(clean_db, key), n, n)
    shutil.copy(V004, folder)
    apply_migrations(clean_db, folder)
    fetched = dict(clean_db.execute(
        'SELECT settlement_period, fetched_at FROM bronze.elexon_fuelhh'
    ).fetchall())
    assert fetched == {
        1: CREATED, 2: CREATED, 3: CREATED, 4: datetime(2026, 12, 9, 23, 59, 59, tzinfo=UTC),
    }


# ------------------------------------------------- V004 is all or nothing


def test_v004_failing_part_way_leaves_nothing_changed(clean_db, tmp_path):
    folder = old_schema(clean_db, tmp_path)
    add_row(clean_db, 'elexon_fuelhh', new_batch(clean_db), 1, 1)
    # A name that V004 wants for its last constraint: the last table fails.
    clean_db.execute(
        'ALTER TABLE bronze.carbon_regional '
        'ADD CONSTRAINT carbon_regional_version_key UNIQUE (region_id)'
    )
    shutil.copy(V004, folder)
    with pytest.raises(psycopg.errors.DuplicateTable):
        apply_migrations(clean_db, folder)
    assert fetched_at_columns(clean_db) == 0
    assert clean_db.execute(
        'SELECT count(*) FROM ops.schema_migrations WHERE version = 4'
    ).fetchone()[0] == 0
    assert _unique_constraints(clean_db)['bronze.elexon_fuelhh'] == {
        OLD_BRONZE_CONSTRAINTS['bronze.elexon_fuelhh']
    }


# -------------------------- V004 on a table with many versions and flat replays

SNAPSHOT = (
    'SELECT id, batch_id, ingested_at, record_hash, settlement_date, settlement_period, '
    'fuel_type, generation_mw, start_time, publish_time FROM bronze.elexon_fuelhh ORDER BY id'
)


def test_v004_keeps_every_row_and_dates_versions_and_flat_replays(clean_db, tmp_path):
    folder = old_schema(clean_db, tmp_path)
    stamped = [
        f'fuelhh/2026/12/0{day}/0{day}0000_20261208T0100Z_20261209T0117Z.json.gz'
        for day in (1, 2, 3)
    ]
    # One key with three versions, in three stamped batches...
    for version, key in enumerate(stamped, start=1):
        add_row(clean_db, 'elexon_fuelhh', new_batch(clean_db, key), 1, version)
    # ...and a flat replay batch (the path shows no time) with rows of its own.
    flat = new_batch(clean_db, '/tmp/fuelhh_2026-12-09.json')
    add_row(clean_db, 'elexon_fuelhh', flat, 1, 9)
    add_row(clean_db, 'elexon_fuelhh', flat, 2, 9)
    before = clean_db.execute(SNAPSHOT).fetchall()

    shutil.copy(V004, folder)
    apply_migrations(clean_db, folder)

    assert clean_db.execute(SNAPSHOT).fetchall() == before  # rows, ids, other columns untouched
    fetched = [r[0] for r in clean_db.execute(
        'SELECT fetched_at FROM bronze.elexon_fuelhh ORDER BY id'
    )]
    assert fetched == [
        datetime(2026, 12, 1, 1, 0, 0, tzinfo=UTC),
        datetime(2026, 12, 2, 2, 0, 0, tzinfo=UTC),
        datetime(2026, 12, 3, 3, 0, 0, tzinfo=UTC),
        CREATED,
        CREATED,
    ]


# ------------------------------------------------------- the undo script, no flags


def test_undo_with_plain_psql_refuses_when_a_newer_migration_exists(db_conn):
    add_row(db_conn, 'elexon_fuelhh', new_batch(db_conn), 1, 1, BASE)
    db_conn.execute("INSERT INTO ops.schema_migrations VALUES (5, 'x', 'x')")

    result = run_psql(UNDO_V004)

    assert 'newer than V004' in result.stderr
    assert fetched_at_columns(db_conn) == 5
    assert _unique_constraints(db_conn)['bronze.elexon_fuelhh'] == {'elexon_fuelhh_version_key'}
    assert db_conn.execute(
        'SELECT count(*) FROM ops.schema_migrations WHERE version = 4'
    ).fetchone()[0] == 1


def test_undo_with_plain_psql_that_fails_part_way_changes_nothing(db_conn):
    batch = new_batch(db_conn)
    for hour in range(3):  # three copies of one (key, hash): the undo wants to delete two
        add_row(db_conn, 'elexon_fuelhh', batch, 1, 1, BASE + timedelta(hours=hour))
    # The old name for the LAST table is taken, so the script fails after
    # having done the four tables before it.
    db_conn.execute(
        'ALTER TABLE bronze.carbon_regional ADD CONSTRAINT '
        f"{OLD_BRONZE_CONSTRAINTS['bronze.carbon_regional']} UNIQUE (region_id)"
    )

    result = run_psql(UNDO_V004)

    assert 'already exists' in result.stderr
    assert fetched_at_columns(db_conn) == 5
    assert count_rows(db_conn, 'elexon_fuelhh') == 3
    assert db_conn.execute(
        "SELECT to_regclass('ops.undo_v004_removed')"
    ).fetchone()[0] is None
    assert db_conn.execute(
        'SELECT count(*) FROM ops.schema_migrations WHERE version = 4'
    ).fetchone()[0] == 1
    assert _unique_constraints(db_conn)['bronze.elexon_fuelhh'] == {'elexon_fuelhh_version_key'}


def test_undo_with_plain_psql_works_and_can_be_followed_by_a_second_cycle(db_conn, tmp_path):
    batch = new_batch(db_conn)
    for hour in range(3):
        add_row(db_conn, 'elexon_fuelhh', batch, 1, 1, BASE + timedelta(hours=hour))

    first = run_psql(UNDO_V004)
    assert 'ERROR' not in first.stderr
    assert fetched_at_columns(db_conn) == 0
    assert count_rows(db_conn, 'elexon_fuelhh') == 1

    # Apply V004 again, load with the new code, and undo a second time.
    assert apply_migrations(db_conn, migrations_up_to(tmp_path, 4)) == [4]
    payload = fixture_json('fuelhh_2026-12-09.json')
    record = next(r for r in payload['data'] if r['fuelType'] == 'WIND')
    fuelhh = SOURCES['fuelhh']
    run_id = start_run(db_conn, 'manual')
    for generation, hour in ((100, 1), (200, 2), (100, 3)):
        parsed = fuelhh.parse({'data': [dict(record, generation=generation)]})
        load_batch(db_conn, fuelhh, run_id, None, 'k', 'sha', 200, parsed,
                   fetched_at=BASE + timedelta(hours=hour))
    second = run_psql(UNDO_V004)
    assert 'ERROR' not in second.stderr
    assert fetched_at_columns(db_conn) == 0
    removed = db_conn.execute('SELECT count(*) FROM ops.undo_v004_removed').fetchone()[0]
    assert removed == 2 + 1  # two from the first undo, one (A@1) from the second


def test_undo_stops_when_the_removed_table_belongs_to_someone_else(db_conn):
    try:
        db_conn.execute('CREATE ROLE pr1b_other_owner')
    except psycopg.errors.InsufficientPrivilege:
        pytest.skip('the test role cannot create roles')
    try:
        db_conn.execute(
            'CREATE TABLE ops.undo_v004_removed '
            '(source_table text NOT NULL, row_data jsonb NOT NULL, '
            'removed_at timestamptz NOT NULL DEFAULT now())'
        )
        db_conn.execute('ALTER TABLE ops.undo_v004_removed OWNER TO pr1b_other_owner')
        result = run_psql(UNDO_V004)
        assert 'owned by another role' in result.stderr
        assert fetched_at_columns(db_conn) == 5
    finally:
        db_conn.execute('DROP TABLE IF EXISTS ops.undo_v004_removed')
        db_conn.execute('DROP ROLE IF EXISTS pr1b_other_owner')


@pytest.mark.parametrize('table', sorted(ROW_SQL))
def test_undo_with_no_repeats_removes_nothing(db_conn, table):
    batch = new_batch(db_conn)
    for n in range(1, 4):
        add_row(db_conn, table, batch, n, n, BASE + timedelta(hours=n))
    for other in set(ROW_SQL) - {table}:
        add_row(db_conn, other, batch, 1, 1, BASE)

    assert 'ERROR' not in run_psql(UNDO_V004).stderr

    assert count_rows(db_conn, table) == 3
    assert db_conn.execute('SELECT count(*) FROM ops.undo_v004_removed').fetchone()[0] == 0
    assert _unique_constraints(db_conn) == {t: {n} for t, n in OLD_BRONZE_CONSTRAINTS.items()}


@pytest.mark.parametrize('table', sorted(ROW_SQL))
def test_undo_keeps_only_the_highest_id_of_many_repeats(db_conn, table):
    batch = new_batch(db_conn)
    for hour in range(40):  # 40 copies of one (key, hash)
        add_row(db_conn, table, batch, 1, 7, BASE + timedelta(hours=hour))
    add_row(db_conn, table, batch, 1, 8, BASE + timedelta(hours=50))  # another value, same key

    assert 'ERROR' not in run_psql(UNDO_V004).stderr

    survivors = db_conn.execute(
        f'SELECT id, record_hash FROM bronze.{table} ORDER BY id'
    ).fetchall()
    assert [s[0] for s in survivors] == [40, 41]  # the last copy of hash 7, and hash 8
    removed = db_conn.execute(
        'SELECT count(*), min((row_data->>\'id\')::int), max((row_data->>\'id\')::int) '
        'FROM ops.undo_v004_removed WHERE source_table = %s', (f'bronze.{table}',)
    ).fetchone()
    assert removed == (39, 1, 39)


def test_undo_makes_the_highest_id_the_value_fetched_last(db_conn):
    # An older response replayed after a newer fetch gets a higher id.
    payload = fixture_json('fuelhh_2026-12-09.json')
    record = next(r for r in payload['data']
                  if r['fuelType'] == 'WIND' and r['settlementPeriod'] == 2)
    fuelhh = SOURCES['fuelhh']
    run_id = start_run(db_conn, 'manual')
    for generation, hour in ((15091, 5), (15089, 0)):  # C fetched 05:00, then E fetched 00:00
        parsed = fuelhh.parse({'data': [dict(record, generation=generation)]})
        stored = load_batch(db_conn, fuelhh, run_id, None, 'k', 'sha', 200, parsed,
                            fetched_at=BASE + timedelta(hours=hour))
        assert stored.inserted == 1

    assert 'ERROR' not in run_psql(UNDO_V004).stderr

    # What the code from before this change reads as newest: the highest id.
    survivors = db_conn.execute(
        'SELECT id, generation_mw FROM bronze.elexon_fuelhh ORDER BY id DESC'
    ).fetchall()
    assert survivors == [(1, 15091)]  # the value fetched last
    saved = db_conn.execute(
        "SELECT (row_data->>'id')::int, (row_data->>'generation_mw')::int "
        'FROM ops.undo_v004_removed'
    ).fetchall()
    assert saved == [(2, 15089)]


def test_repo_root_has_the_script():
    assert (REPO_ROOT / 'scripts' / 'undo_v004.sql').is_file()


# ----------------------------- upgrade path through dbt: 1a macro, V004, 1b macro

OLD_MACRO = """{% macro latest_version(relation, key) -%}
    select *
    from (
        select
            b.*,
            row_number() over (
                partition by {{ key | join(', ') }} order by b.id desc
            ) as version_rank
        from {{ relation }} as b
        {% if is_incremental() %}
        where b.id > (select coalesce(max(_bronze_id), 0) from {{ this }})
        {% endif %}
    ) as ranked
    where version_rank = 1
{%- endmacro %}
"""


def dbt_in(project, *args) -> bool:
    dbt_main = pytest.importorskip('dbt.cli.main')
    result = dbt_main.dbtRunner().invoke(
        [*args, '--project-dir', str(project), '--profiles-dir', str(project), '--quiet',
         '--vars', '{period_check_start: "2026-01-01", missing_day_check_days: 0}']
    )
    return result.success


def silver_wind(conn):
    return dict(conn.execute(
        "SELECT settlement_period, generation_mw FROM silver.silver_generation_by_fuel "
        "WHERE fuel_type = 'WIND' ORDER BY 1"
    ).fetchall())


def test_silver_built_before_v004_carries_on_correctly_after_it(db_conn_old, tmp_path):
    conn, folder = db_conn_old
    # Bronze as the 1a code left it: key 1 has versions 100 then 200, key 2 has 50.
    first = new_batch(conn, created_at=datetime(2026, 12, 9, 1, 0, tzinfo=UTC))
    second = new_batch(conn, created_at=datetime(2026, 12, 9, 2, 0, tzinfo=UTC))
    add_row(conn, 'elexon_fuelhh', first, 1, 1)
    add_row(conn, 'elexon_fuelhh', first, 2, 3)
    add_row(conn, 'elexon_fuelhh', second, 1, 2)
    conn.execute("UPDATE bronze.elexon_fuelhh SET generation_mw = 100 WHERE id = 1")
    conn.execute("UPDATE bronze.elexon_fuelhh SET generation_mw = 50 WHERE id = 2")
    conn.execute("UPDATE bronze.elexon_fuelhh SET generation_mw = 200 WHERE id = 3")

    project = tmp_path / 'dbt'
    shutil.copytree(REPO_ROOT / 'dbt', project, ignore=shutil.ignore_patterns('target', 'logs'))
    real_macro = (project / 'macros' / 'latest_version.sql').read_text()
    (project / 'macros' / 'latest_version.sql').write_text(OLD_MACRO)
    assert dbt_in(project, 'run', '--select', 'silver_generation_by_fuel')
    assert silver_wind(conn) == {1: 200, 2: 50}

    # V004 arrives, then the new macro and the first incremental run.
    shutil.copy(V004, folder)
    assert apply_migrations(conn, folder) == [4]
    (project / 'macros' / 'latest_version.sql').write_text(real_macro)

    fuelhh = SOURCES['fuelhh']
    payload = fixture_json('fuelhh_2026-12-09.json')
    record = next(r for r in payload['data']
                  if r['fuelType'] == 'WIND' and r['settlementPeriod'] == 1)
    run_id = start_run(conn, 'manual')
    # A newer value for key 1 and a first value for key 3.
    # A late replay of an older response (key 2 = 999, fetched before the 50) must lose.
    for period, generation, hour, minute in ((1, 300, 1, 0), (3, 70, 1, 0), (2, 999, 0, 30)):
        start = to_utc_z(period_start_utc(date(2026, 12, 9), period))
        row = dict(record, settlementPeriod=period, generation=generation, startTime=start)
        parsed = fuelhh.parse({'data': [row]})
        assert parsed.rows, parsed.rejects
        day = 10 if hour else 9
        stored = load_batch(conn, fuelhh, run_id, None, 'k', 'sha', 200, parsed,
                            fetched_at=datetime(2026, 12, day, hour, minute, tzinfo=UTC))
        assert stored.inserted == 1
    assert dbt_in(project, 'run', '--select', 'silver_generation_by_fuel')
    assert silver_wind(conn) == {1: 300, 2: 50, 3: 70}

    everything = 'SELECT * FROM silver.silver_generation_by_fuel ORDER BY 1,2,3'
    before = conn.execute(everything).fetchall()
    assert dbt_in(project, 'run', '--full-refresh', '--select', 'silver_generation_by_fuel')
    assert conn.execute(everything).fetchall() == before


@pytest.fixture
def db_conn_old(clean_db, tmp_path):
    return clean_db, old_schema(clean_db, tmp_path)
