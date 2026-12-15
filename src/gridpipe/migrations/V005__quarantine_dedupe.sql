-- V005: ops.quarantine keeps ONE row for each bad record, however often it is set aside.
--
-- Why
--   The hourly run looks back several days, so the same bad record is rejected
--   again and again (about 190 times in 8 days). Each time it added a row, so the
--   table grew and the status page counted the same record over and over.
--
-- What changes
--   * ops.quarantine gets record_hash (a generated column: sha256 of the record's
--     jsonb text, which does not depend on key order or spacing), last_seen_at and
--     seen_count.
--   * A unique key (source, reason, record_hash). The loader now upserts: a repeat
--     adds 1 to seen_count and sets last_seen_at, and adds no row.
--   * From now on: quarantined_at = first seen, last_seen_at = last seen,
--     seen_count = how many times the record was set aside.
--
-- Rows that are already there
--   Repeated rows are merged into the row with the lowest id (its batch_id stays).
--   quarantined_at becomes the earliest time, last_seen_at the latest, seen_count
--   the number of merged rows. The other rows are deleted. Bronze is not touched.
--
-- Undoing it
--   A code revert is not enough: the old INSERT would hit the unique key.
--   Use scripts/undo_v005.sql (see docs/RUNBOOK.md, "Undo the quarantine change (V005)").
--   The merged rows and their counts are not restored.
--
-- Size
--   One table rewrite, one GROUP BY, one DELETE and one index, on ops.quarantine
--   only. Measured times are in docs/RUNBOOK.md ("Before and after merging the
--   quarantine change (V005)"). The table is locked until the end; if the lock
--   cannot be had within 30 seconds the migration fails cleanly and the next
--   hourly run tries again.

SET LOCAL lock_timeout = '30s';

CREATE FUNCTION ops.quarantine_record_hash(record jsonb) RETURNS bytea
LANGUAGE sql IMMUTABLE PARALLEL SAFE
AS $$ SELECT pg_catalog.sha256(pg_catalog.convert_to(record::text, 'UTF8')) $$;

ALTER TABLE ops.quarantine
    ADD COLUMN record_hash bytea GENERATED ALWAYS AS (ops.quarantine_record_hash(record)) STORED,
    ADD COLUMN last_seen_at timestamptz,
    ADD COLUMN seen_count integer NOT NULL DEFAULT 1;

CREATE TEMP TABLE quarantine_groups ON COMMIT DROP AS
SELECT min(id) AS keep_id,
       min(quarantined_at) AS first_seen,
       max(quarantined_at) AS last_seen,
       count(*) AS n
FROM ops.quarantine
GROUP BY source, reason, record_hash;

UPDATE ops.quarantine AS q
SET quarantined_at = g.first_seen, last_seen_at = g.last_seen, seen_count = g.n
FROM quarantine_groups AS g
WHERE q.id = g.keep_id;

DELETE FROM ops.quarantine AS q
WHERE NOT EXISTS (SELECT 1 FROM quarantine_groups AS g WHERE g.keep_id = q.id);

ALTER TABLE ops.quarantine
    ALTER COLUMN last_seen_at SET NOT NULL,
    ALTER COLUMN last_seen_at SET DEFAULT now(),
    ADD CONSTRAINT quarantine_record_key UNIQUE (source, reason, record_hash);

CREATE INDEX quarantine_last_seen_at_idx ON ops.quarantine (last_seen_at);
