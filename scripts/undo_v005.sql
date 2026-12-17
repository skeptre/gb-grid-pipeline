-- Undo V005 (ops.quarantine kept once per record): put the schema back as it was after V004.
--
-- WHEN TO USE IT
--   Only to roll back the quarantine change. A plain code revert is NOT enough:
--   the old code inserts a row every time, and V005's unique key refuses repeats.
--
-- ROLLBACK ORDER (docs/RUNBOOK.md, "Undo the quarantine change (V005)")
--   1. Disable the Pipeline workflow and make sure no run is in progress.
--   2. Check you are on the right database:
--          select current_database(), inet_server_addr();
--   3. Run this script with the database settings from .env.pipeline (the pipeline login):
--          psql -f scripts/undo_v005.sql
--      The whole script is ONE statement (one DO block): it completes or changes
--      nothing. Add -v ON_ERROR_STOP=1 to get a non-zero exit code when it refuses.
--   4. Merge the revert of the code change.
--   5. Enable the workflow again.
--
-- WHAT IT DOES
--   * Refuses unless V005 is applied and is the newest applied migration.
--   * Locks ops.quarantine, drops the unique key, the columns record_hash,
--     last_seen_at (its index goes with it) and seen_count, and the function.
--   * Deletes version 5 from ops.schema_migrations.
--   * NOT restored: the duplicate rows V005 merged, and their counts. The old
--     code works on the merged table.
--
-- Plain SQL, no psql meta-commands, so the tests can run it with psycopg too.

DO $undo$
BEGIN
    IF NOT EXISTS (SELECT 1 FROM ops.schema_migrations WHERE version = 5) THEN
        RAISE EXCEPTION 'V005 is not applied (or was already undone). Nothing to do.';
    END IF;
    IF EXISTS (SELECT 1 FROM ops.schema_migrations WHERE version > 5) THEN
        RAISE EXCEPTION 'A migration newer than V005 is applied. Undo it first; this script only undoes V005.';
    END IF;

    LOCK TABLE ops.quarantine IN ACCESS EXCLUSIVE MODE;

    ALTER TABLE ops.quarantine DROP CONSTRAINT quarantine_record_key;
    ALTER TABLE ops.quarantine
        DROP COLUMN record_hash,
        DROP COLUMN last_seen_at,
        DROP COLUMN seen_count;
    DROP FUNCTION ops.quarantine_record_hash(jsonb);

    DELETE FROM ops.schema_migrations WHERE version = 5;
END $undo$;
