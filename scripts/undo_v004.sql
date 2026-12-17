-- Undo V004 (bronze.fetched_at): put the schema back as it was after V003.
--
-- WHEN TO USE IT
--   Only to roll back the change "bronze versions ordered by fetch time". A
--   plain code revert is NOT enough: the old code does not write fetched_at,
--   which is NOT NULL, so loading would fail.
--
-- ROLLBACK ORDER (docs/RUNBOOK.md, "Undo the fetch-time change")
--   1. Make sure no pipeline run is in progress (or disable the Pipeline workflow).
--   2. Check you are on the right database:
--          select current_database(), inet_server_addr();
--   3. Run this script with the database settings from .env.pipeline (the pipeline login):
--          psql -f scripts/undo_v004.sql
--      No psql flags are needed. The whole script is ONE statement (one DO
--      block), so it either completes or changes nothing. Add
--      -v ON_ERROR_STOP=1 to get a non-zero exit code when it refuses.
--   4. Merge the revert of the code change.
--   5. Enable the workflow again.
--   6. The undo already makes the highest id the value fetched last (below),
--      so a backfill is not needed for correctness. Rows it set aside are in
--      ops.undo_v004_removed if you want to look at them.
--
-- WHAT IT DOES
--   * Refuses to run unless V004 is the newest applied migration.
--   * Refuses if ops.undo_v004_removed exists and is owned by someone else.
--   * For every key it first sets aside the rows whose id is above the id of the
--     row fetched last (a replayed older file gets a high id). The old code reads
--     "newest" as "highest id", so after this the highest id IS the value fetched
--     last. (The old code cannot store a value that is already stored under a
--     lower id, so a backfill after the undo could not repair this.)
--   * Where a (key, record_hash) pair is stored more than once (a value that
--     came back: A, B, A), it keeps the row with the HIGHEST id, because the
--     old code reads "newest" as "highest id". A@1, B@2, A@3 leaves ids 2 and 3.
--   * Copies every row it removes into ops.undo_v004_removed (as JSON) first.
--     That table stays; the old code ignores it. Drop it when it is not needed.
--   * Drops fetched_at, puts back the original unique constraints under their
--     original names, and deletes version 4 from ops.schema_migrations.
--
-- Plain SQL, no psql meta-commands, so the tests can run it with psycopg too.

DO $undo$
BEGIN
    IF NOT EXISTS (SELECT 1 FROM ops.schema_migrations WHERE version = 4) THEN
        RAISE EXCEPTION 'V004 is not applied (or was already undone). Nothing to do.';
    END IF;
    IF EXISTS (SELECT 1 FROM ops.schema_migrations WHERE version > 4) THEN
        RAISE EXCEPTION 'A migration newer than V004 is applied. Undo it first; this script only undoes V004.';
    END IF;
    IF EXISTS (
        SELECT 1 FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace
        WHERE n.nspname = 'ops' AND c.relname = 'undo_v004_removed'
          AND pg_get_userbyid(c.relowner) <> current_user
    ) THEN
        RAISE EXCEPTION 'ops.undo_v004_removed exists and is owned by another role. Stop and look at it.';
    END IF;

    -- No load may run while the schema changes.
    LOCK TABLE bronze.elexon_fuelhh, bronze.elexon_demand, bronze.elexon_windfor, bronze.elexon_freq, bronze.carbon_regional IN ACCESS EXCLUSIVE MODE;

    ALTER TABLE bronze.elexon_fuelhh DROP CONSTRAINT elexon_fuelhh_version_key;
    ALTER TABLE bronze.elexon_demand DROP CONSTRAINT elexon_demand_version_key;
    ALTER TABLE bronze.elexon_windfor DROP CONSTRAINT elexon_windfor_version_key;
    ALTER TABLE bronze.elexon_freq DROP CONSTRAINT elexon_freq_version_key;
    ALTER TABLE bronze.carbon_regional DROP CONSTRAINT carbon_regional_version_key;

    CREATE TABLE IF NOT EXISTS ops.undo_v004_removed (
        source_table  text NOT NULL,
        row_data      jsonb NOT NULL,
        removed_at    timestamptz NOT NULL DEFAULT now()
    );

    -- bronze.elexon_fuelhh: the old code reads "newest" as "highest id". Set aside every row
    -- whose id is above the id of its key's newest row by (fetched_at, id), so
    -- that the highest id left is the value fetched last (a replayed older file
    -- got a high id but must not win).
    CREATE TEMP TABLE undo_newest_elexon_fuelhh ON COMMIT DROP AS
    SELECT DISTINCT ON (settlement_date, settlement_period, fuel_type) settlement_date, settlement_period, fuel_type, id
    FROM bronze.elexon_fuelhh ORDER BY settlement_date, settlement_period, fuel_type, fetched_at DESC, id DESC;

    INSERT INTO ops.undo_v004_removed (source_table, row_data)
    SELECT 'bronze.elexon_fuelhh', to_jsonb(a) FROM bronze.elexon_fuelhh AS a
    JOIN undo_newest_elexon_fuelhh AS n ON a.settlement_date = n.settlement_date AND a.settlement_period = n.settlement_period AND a.fuel_type = n.fuel_type WHERE a.id > n.id;

    DELETE FROM bronze.elexon_fuelhh AS a USING undo_newest_elexon_fuelhh AS n
    WHERE a.settlement_date = n.settlement_date AND a.settlement_period = n.settlement_period AND a.fuel_type = n.fuel_type AND a.id > n.id;

    -- bronze.elexon_fuelhh: save, then delete, the older copies of a repeated (key, record_hash)
    INSERT INTO ops.undo_v004_removed (source_table, row_data)
    SELECT 'bronze.elexon_fuelhh', to_jsonb(a) FROM bronze.elexon_fuelhh AS a
    WHERE EXISTS (SELECT 1 FROM bronze.elexon_fuelhh AS b WHERE b.settlement_date = a.settlement_date AND b.settlement_period = a.settlement_period AND b.fuel_type = a.fuel_type AND b.record_hash = a.record_hash AND a.id < b.id);

    DELETE FROM bronze.elexon_fuelhh AS a USING bronze.elexon_fuelhh AS b
    WHERE b.settlement_date = a.settlement_date AND b.settlement_period = a.settlement_period AND b.fuel_type = a.fuel_type AND b.record_hash = a.record_hash AND a.id < b.id;

    ALTER TABLE bronze.elexon_fuelhh
        DROP COLUMN fetched_at,
        ADD CONSTRAINT elexon_fuelhh_settlement_date_settlement_period_fuel_type_r_key UNIQUE (settlement_date, settlement_period, fuel_type, record_hash);

    -- bronze.elexon_demand: the old code reads "newest" as "highest id". Set aside every row
    -- whose id is above the id of its key's newest row by (fetched_at, id), so
    -- that the highest id left is the value fetched last (a replayed older file
    -- got a high id but must not win).
    CREATE TEMP TABLE undo_newest_elexon_demand ON COMMIT DROP AS
    SELECT DISTINCT ON (settlement_date, settlement_period) settlement_date, settlement_period, id
    FROM bronze.elexon_demand ORDER BY settlement_date, settlement_period, fetched_at DESC, id DESC;

    INSERT INTO ops.undo_v004_removed (source_table, row_data)
    SELECT 'bronze.elexon_demand', to_jsonb(a) FROM bronze.elexon_demand AS a
    JOIN undo_newest_elexon_demand AS n ON a.settlement_date = n.settlement_date AND a.settlement_period = n.settlement_period WHERE a.id > n.id;

    DELETE FROM bronze.elexon_demand AS a USING undo_newest_elexon_demand AS n
    WHERE a.settlement_date = n.settlement_date AND a.settlement_period = n.settlement_period AND a.id > n.id;

    -- bronze.elexon_demand: save, then delete, the older copies of a repeated (key, record_hash)
    INSERT INTO ops.undo_v004_removed (source_table, row_data)
    SELECT 'bronze.elexon_demand', to_jsonb(a) FROM bronze.elexon_demand AS a
    WHERE EXISTS (SELECT 1 FROM bronze.elexon_demand AS b WHERE b.settlement_date = a.settlement_date AND b.settlement_period = a.settlement_period AND b.record_hash = a.record_hash AND a.id < b.id);

    DELETE FROM bronze.elexon_demand AS a USING bronze.elexon_demand AS b
    WHERE b.settlement_date = a.settlement_date AND b.settlement_period = a.settlement_period AND b.record_hash = a.record_hash AND a.id < b.id;

    ALTER TABLE bronze.elexon_demand
        DROP COLUMN fetched_at,
        ADD CONSTRAINT elexon_demand_settlement_date_settlement_period_record_hash_key UNIQUE (settlement_date, settlement_period, record_hash);

    -- bronze.elexon_windfor: the old code reads "newest" as "highest id". Set aside every row
    -- whose id is above the id of its key's newest row by (fetched_at, id), so
    -- that the highest id left is the value fetched last (a replayed older file
    -- got a high id but must not win).
    CREATE TEMP TABLE undo_newest_elexon_windfor ON COMMIT DROP AS
    SELECT DISTINCT ON (publish_time, start_time) publish_time, start_time, id
    FROM bronze.elexon_windfor ORDER BY publish_time, start_time, fetched_at DESC, id DESC;

    INSERT INTO ops.undo_v004_removed (source_table, row_data)
    SELECT 'bronze.elexon_windfor', to_jsonb(a) FROM bronze.elexon_windfor AS a
    JOIN undo_newest_elexon_windfor AS n ON a.publish_time = n.publish_time AND a.start_time = n.start_time WHERE a.id > n.id;

    DELETE FROM bronze.elexon_windfor AS a USING undo_newest_elexon_windfor AS n
    WHERE a.publish_time = n.publish_time AND a.start_time = n.start_time AND a.id > n.id;

    -- bronze.elexon_windfor: save, then delete, the older copies of a repeated (key, record_hash)
    INSERT INTO ops.undo_v004_removed (source_table, row_data)
    SELECT 'bronze.elexon_windfor', to_jsonb(a) FROM bronze.elexon_windfor AS a
    WHERE EXISTS (SELECT 1 FROM bronze.elexon_windfor AS b WHERE b.publish_time = a.publish_time AND b.start_time = a.start_time AND b.record_hash = a.record_hash AND a.id < b.id);

    DELETE FROM bronze.elexon_windfor AS a USING bronze.elexon_windfor AS b
    WHERE b.publish_time = a.publish_time AND b.start_time = a.start_time AND b.record_hash = a.record_hash AND a.id < b.id;

    ALTER TABLE bronze.elexon_windfor
        DROP COLUMN fetched_at,
        ADD CONSTRAINT elexon_windfor_publish_time_start_time_record_hash_key UNIQUE (publish_time, start_time, record_hash);

    -- bronze.elexon_freq: the old code reads "newest" as "highest id". Set aside every row
    -- whose id is above the id of its key's newest row by (fetched_at, id), so
    -- that the highest id left is the value fetched last (a replayed older file
    -- got a high id but must not win).
    CREATE TEMP TABLE undo_newest_elexon_freq ON COMMIT DROP AS
    SELECT DISTINCT ON (measurement_time) measurement_time, id
    FROM bronze.elexon_freq ORDER BY measurement_time, fetched_at DESC, id DESC;

    INSERT INTO ops.undo_v004_removed (source_table, row_data)
    SELECT 'bronze.elexon_freq', to_jsonb(a) FROM bronze.elexon_freq AS a
    JOIN undo_newest_elexon_freq AS n ON a.measurement_time = n.measurement_time WHERE a.id > n.id;

    DELETE FROM bronze.elexon_freq AS a USING undo_newest_elexon_freq AS n
    WHERE a.measurement_time = n.measurement_time AND a.id > n.id;

    -- bronze.elexon_freq: save, then delete, the older copies of a repeated (key, record_hash)
    INSERT INTO ops.undo_v004_removed (source_table, row_data)
    SELECT 'bronze.elexon_freq', to_jsonb(a) FROM bronze.elexon_freq AS a
    WHERE EXISTS (SELECT 1 FROM bronze.elexon_freq AS b WHERE b.measurement_time = a.measurement_time AND b.record_hash = a.record_hash AND a.id < b.id);

    DELETE FROM bronze.elexon_freq AS a USING bronze.elexon_freq AS b
    WHERE b.measurement_time = a.measurement_time AND b.record_hash = a.record_hash AND a.id < b.id;

    ALTER TABLE bronze.elexon_freq
        DROP COLUMN fetched_at,
        ADD CONSTRAINT elexon_freq_measurement_time_record_hash_key UNIQUE (measurement_time, record_hash);

    -- bronze.carbon_regional: the old code reads "newest" as "highest id". Set aside every row
    -- whose id is above the id of its key's newest row by (fetched_at, id), so
    -- that the highest id left is the value fetched last (a replayed older file
    -- got a high id but must not win).
    CREATE TEMP TABLE undo_newest_carbon_regional ON COMMIT DROP AS
    SELECT DISTINCT ON (region_id, period_start) region_id, period_start, id
    FROM bronze.carbon_regional ORDER BY region_id, period_start, fetched_at DESC, id DESC;

    INSERT INTO ops.undo_v004_removed (source_table, row_data)
    SELECT 'bronze.carbon_regional', to_jsonb(a) FROM bronze.carbon_regional AS a
    JOIN undo_newest_carbon_regional AS n ON a.region_id = n.region_id AND a.period_start = n.period_start WHERE a.id > n.id;

    DELETE FROM bronze.carbon_regional AS a USING undo_newest_carbon_regional AS n
    WHERE a.region_id = n.region_id AND a.period_start = n.period_start AND a.id > n.id;

    -- bronze.carbon_regional: save, then delete, the older copies of a repeated (key, record_hash)
    INSERT INTO ops.undo_v004_removed (source_table, row_data)
    SELECT 'bronze.carbon_regional', to_jsonb(a) FROM bronze.carbon_regional AS a
    WHERE EXISTS (SELECT 1 FROM bronze.carbon_regional AS b WHERE b.region_id = a.region_id AND b.period_start = a.period_start AND b.record_hash = a.record_hash AND a.id < b.id);

    DELETE FROM bronze.carbon_regional AS a USING bronze.carbon_regional AS b
    WHERE b.region_id = a.region_id AND b.period_start = a.period_start AND b.record_hash = a.record_hash AND a.id < b.id;

    ALTER TABLE bronze.carbon_regional
        DROP COLUMN fetched_at,
        ADD CONSTRAINT carbon_regional_region_id_period_start_record_hash_key UNIQUE (region_id, period_start, record_hash);

    DELETE FROM ops.schema_migrations WHERE version = 4;
END $undo$;
