-- V004: every bronze row now records WHEN its response was fetched.
--
-- What changes
--   * bronze.<table> gets a column fetched_at (the time the API answered).
--   * The uniqueness rule changes from (key, record_hash) to
--     (key, fetched_at, record_hash). The same value can now be stored again
--     when it comes back after a different value (A, then B, then A again).
--   * Silver keeps, for each key, the version with the newest fetched_at
--     (ties: the higher id), no longer the one with the highest id.
--
-- Rows that are already there
--   fetched_at is read from the file name of the raw response, stored in
--   ops.ingest_batches.raw_key (.../yyyy/mm/dd/hhmmss_<start>_<end>.json.gz).
--   If the name does not show a time (a replay of a plain file), or shows an
--   impossible date, the time the batch was recorded (created_at) is used.
--   The column is NOT NULL with no default, so code from before this change
--   fails loudly instead of storing rows without a time.
--
-- Undoing it
--   A code revert is not enough: the old code cannot load into this schema.
--   Use scripts/undo_v004.sql (see docs/RUNBOOK.md, "Undo the fetch-time change").
--
-- Size
--   Every bronze row is rewritten once, with an exclusive lock on the five
--   bronze tables until the end, and disk use roughly doubles until a VACUUM.
--   That is seconds for a small database and too long for a big one, so
--   above 1,500,000 bronze rows the migration refuses to run by itself and
--   says how to run it by hand (see docs/RUNBOOK.md).
--   (gridpipe.v004_max_rows can only LOWER the 1,500,000 limit; the tests use it.)

DO $guard$
DECLARE
    total bigint;
    max_rows bigint := least(
        coalesce(nullif(current_setting('gridpipe.v004_max_rows', true), ''), '1500000')::bigint,
        1500000);
BEGIN
    SELECT (SELECT count(*) FROM bronze.elexon_fuelhh) + (SELECT count(*) FROM bronze.elexon_demand)
         + (SELECT count(*) FROM bronze.elexon_windfor) + (SELECT count(*) FROM bronze.elexon_freq)
         + (SELECT count(*) FROM bronze.carbon_regional)
    INTO total;
    IF total > max_rows AND coalesce(current_setting('gridpipe.v004_confirm', true), '') <> 'yes' THEN
        RAISE EXCEPTION 'bronze is large (% rows); disable the Pipeline workflow and run the migration from your computer: PGOPTIONS=''-c gridpipe.v004_confirm=yes'' uv run gridpipe --env-file .env.azure migrate', total;
    END IF;
END $guard$;

CREATE FUNCTION pg_temp.raw_key_fetched_at(key text, fallback timestamptz)
RETURNS timestamptz LANGUAGE plpgsql AS $$
DECLARE
    m text[] := regexp_match(key,
        '(\d{4})[/\\](\d{2})[/\\](\d{2})[/\\](\d{2})(\d{2})(\d{2})_\d{8}T\d{4}Z_\d{8}T\d{4}Z\.json(\.gz)?$');
BEGIN
    IF m IS NULL THEN
        RETURN fallback;
    END IF;
    IF m[4]::int >= 24 OR m[5]::int >= 60 OR m[6]::int >= 60 THEN
        RETURN fallback;  -- not a time of day (the Python reader refuses these too)
    END IF;
    RETURN make_timestamptz(m[1]::int, m[2]::int, m[3]::int, m[4]::int, m[5]::int, m[6]::int, 'UTC');
EXCEPTION WHEN data_exception THEN
    RETURN fallback;  -- an impossible date or time in the name, for example 30 February
END $$;

CREATE TEMP TABLE batch_fetched_at ON COMMIT DROP AS
SELECT batch_id, pg_temp.raw_key_fetched_at(raw_key, created_at) AS fetched_at
FROM ops.ingest_batches;

ALTER TABLE bronze.elexon_fuelhh ADD COLUMN fetched_at timestamptz;
UPDATE bronze.elexon_fuelhh AS t SET fetched_at = f.fetched_at
FROM batch_fetched_at AS f WHERE f.batch_id = t.batch_id;
ALTER TABLE bronze.elexon_fuelhh
    ALTER COLUMN fetched_at SET NOT NULL,
    DROP CONSTRAINT elexon_fuelhh_settlement_date_settlement_period_fuel_type_r_key,
    ADD CONSTRAINT elexon_fuelhh_version_key UNIQUE (settlement_date, settlement_period, fuel_type, fetched_at, record_hash);

ALTER TABLE bronze.elexon_demand ADD COLUMN fetched_at timestamptz;
UPDATE bronze.elexon_demand AS t SET fetched_at = f.fetched_at
FROM batch_fetched_at AS f WHERE f.batch_id = t.batch_id;
ALTER TABLE bronze.elexon_demand
    ALTER COLUMN fetched_at SET NOT NULL,
    DROP CONSTRAINT elexon_demand_settlement_date_settlement_period_record_hash_key,
    ADD CONSTRAINT elexon_demand_version_key UNIQUE (settlement_date, settlement_period, fetched_at, record_hash);

ALTER TABLE bronze.elexon_windfor ADD COLUMN fetched_at timestamptz;
UPDATE bronze.elexon_windfor AS t SET fetched_at = f.fetched_at
FROM batch_fetched_at AS f WHERE f.batch_id = t.batch_id;
ALTER TABLE bronze.elexon_windfor
    ALTER COLUMN fetched_at SET NOT NULL,
    DROP CONSTRAINT elexon_windfor_publish_time_start_time_record_hash_key,
    ADD CONSTRAINT elexon_windfor_version_key UNIQUE (publish_time, start_time, fetched_at, record_hash);

ALTER TABLE bronze.elexon_freq ADD COLUMN fetched_at timestamptz;
UPDATE bronze.elexon_freq AS t SET fetched_at = f.fetched_at
FROM batch_fetched_at AS f WHERE f.batch_id = t.batch_id;
ALTER TABLE bronze.elexon_freq
    ALTER COLUMN fetched_at SET NOT NULL,
    DROP CONSTRAINT elexon_freq_measurement_time_record_hash_key,
    ADD CONSTRAINT elexon_freq_version_key UNIQUE (measurement_time, fetched_at, record_hash);

ALTER TABLE bronze.carbon_regional ADD COLUMN fetched_at timestamptz;
UPDATE bronze.carbon_regional AS t SET fetched_at = f.fetched_at
FROM batch_fetched_at AS f WHERE f.batch_id = t.batch_id;
ALTER TABLE bronze.carbon_regional
    ALTER COLUMN fetched_at SET NOT NULL,
    DROP CONSTRAINT carbon_regional_region_id_period_start_record_hash_key,
    ADD CONSTRAINT carbon_regional_version_key UNIQUE (region_id, period_start, fetched_at, record_hash);

DROP FUNCTION pg_temp.raw_key_fetched_at(text, timestamptz);
