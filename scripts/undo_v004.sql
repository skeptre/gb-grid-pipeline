-- Undo V004 (bronze.fetched_at): put the schema back as it was after V003.
--
-- WHEN TO USE IT
--   Only to roll back PR "bronze versions ordered by fetch time". A plain code
--   revert is NOT enough: the old code does not write fetched_at, which is
--   NOT NULL, so loading would fail.
--
-- ROLLBACK ORDER (docs/RUNBOOK.md, "Undo the fetch-time change")
--   1. Make sure no pipeline run is in progress (or disable the Pipeline workflow).
--   2. Run this script, in one transaction, with the database settings from
--      .env.azure:
--          psql -v ON_ERROR_STOP=1 --single-transaction -f scripts/undo_v004.sql
--   3. Merge the revert of the code change.
--   4. Enable the workflow again.
--
-- WHAT IT DOES
--   * Refuses to run unless V004 is the newest applied migration.
--   * Where a (key, record_hash) pair is stored more than once (a value that
--     came back: A, B, A), it keeps the row with the HIGHEST id, because the
--     old code reads "newest" as "highest id". A@1, B@2, A@3 leaves ids 2 and 3.
--   * Copies every row it removes into ops.undo_v004_removed (as JSON) first.
--     That table stays; the old code ignores it. Drop it when it is not needed.
--   * Drops fetched_at, puts back the original unique constraints under their
--     original names, and deletes version 4 from ops.schema_migrations.
--   After it, silver models built by the old code work again. Rows that the
--   new code stored are not lost, except the repeats listed above.
--
-- Plain SQL, no psql meta-commands, so the tests can run it with psycopg.

DO $$
BEGIN
    IF NOT EXISTS (SELECT 1 FROM ops.schema_migrations WHERE version = 4) THEN
        RAISE EXCEPTION 'V004 is not applied (or was already undone). Nothing to do.';
    END IF;
    IF EXISTS (SELECT 1 FROM ops.schema_migrations WHERE version > 4) THEN
        RAISE EXCEPTION 'A migration newer than V004 is applied. Undo it first; this script only undoes V004.';
    END IF;
END $$;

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

-- bronze.elexon_fuelhh: save, then delete, the older copies of a repeated (key, record_hash)
INSERT INTO ops.undo_v004_removed (source_table, row_data)
SELECT 'bronze.elexon_fuelhh', to_jsonb(a) FROM bronze.elexon_fuelhh AS a
WHERE EXISTS (SELECT 1 FROM bronze.elexon_fuelhh AS b WHERE b.settlement_date = a.settlement_date AND b.settlement_period = a.settlement_period AND b.fuel_type = a.fuel_type AND b.record_hash = a.record_hash AND a.id < b.id);

DELETE FROM bronze.elexon_fuelhh AS a USING bronze.elexon_fuelhh AS b
WHERE b.settlement_date = a.settlement_date AND b.settlement_period = a.settlement_period AND b.fuel_type = a.fuel_type AND b.record_hash = a.record_hash AND a.id < b.id;

ALTER TABLE bronze.elexon_fuelhh
    DROP COLUMN fetched_at,
    ADD CONSTRAINT elexon_fuelhh_settlement_date_settlement_period_fuel_type_r_key UNIQUE (settlement_date, settlement_period, fuel_type, record_hash);

-- bronze.elexon_demand: save, then delete, the older copies of a repeated (key, record_hash)
INSERT INTO ops.undo_v004_removed (source_table, row_data)
SELECT 'bronze.elexon_demand', to_jsonb(a) FROM bronze.elexon_demand AS a
WHERE EXISTS (SELECT 1 FROM bronze.elexon_demand AS b WHERE b.settlement_date = a.settlement_date AND b.settlement_period = a.settlement_period AND b.record_hash = a.record_hash AND a.id < b.id);

DELETE FROM bronze.elexon_demand AS a USING bronze.elexon_demand AS b
WHERE b.settlement_date = a.settlement_date AND b.settlement_period = a.settlement_period AND b.record_hash = a.record_hash AND a.id < b.id;

ALTER TABLE bronze.elexon_demand
    DROP COLUMN fetched_at,
    ADD CONSTRAINT elexon_demand_settlement_date_settlement_period_record_hash_key UNIQUE (settlement_date, settlement_period, record_hash);

-- bronze.elexon_windfor: save, then delete, the older copies of a repeated (key, record_hash)
INSERT INTO ops.undo_v004_removed (source_table, row_data)
SELECT 'bronze.elexon_windfor', to_jsonb(a) FROM bronze.elexon_windfor AS a
WHERE EXISTS (SELECT 1 FROM bronze.elexon_windfor AS b WHERE b.publish_time = a.publish_time AND b.start_time = a.start_time AND b.record_hash = a.record_hash AND a.id < b.id);

DELETE FROM bronze.elexon_windfor AS a USING bronze.elexon_windfor AS b
WHERE b.publish_time = a.publish_time AND b.start_time = a.start_time AND b.record_hash = a.record_hash AND a.id < b.id;

ALTER TABLE bronze.elexon_windfor
    DROP COLUMN fetched_at,
    ADD CONSTRAINT elexon_windfor_publish_time_start_time_record_hash_key UNIQUE (publish_time, start_time, record_hash);

-- bronze.elexon_freq: save, then delete, the older copies of a repeated (key, record_hash)
INSERT INTO ops.undo_v004_removed (source_table, row_data)
SELECT 'bronze.elexon_freq', to_jsonb(a) FROM bronze.elexon_freq AS a
WHERE EXISTS (SELECT 1 FROM bronze.elexon_freq AS b WHERE b.measurement_time = a.measurement_time AND b.record_hash = a.record_hash AND a.id < b.id);

DELETE FROM bronze.elexon_freq AS a USING bronze.elexon_freq AS b
WHERE b.measurement_time = a.measurement_time AND b.record_hash = a.record_hash AND a.id < b.id;

ALTER TABLE bronze.elexon_freq
    DROP COLUMN fetched_at,
    ADD CONSTRAINT elexon_freq_measurement_time_record_hash_key UNIQUE (measurement_time, record_hash);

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
