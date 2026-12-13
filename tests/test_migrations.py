import shutil

import pytest

from gridpipe.db import MIGRATIONS_DIR, MigrationError, apply_migrations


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
