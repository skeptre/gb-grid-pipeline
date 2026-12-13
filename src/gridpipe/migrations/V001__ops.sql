-- Bookkeeping for the pipeline itself: runs, batches, quarantine, watermarks.
-- ops.schema_migrations is created by the migration runner, not here.

CREATE TABLE ops.pipeline_runs (
    run_id            bigserial PRIMARY KEY,
    started_at        timestamptz NOT NULL DEFAULT now(),
    finished_at       timestamptz,
    trigger           text NOT NULL CHECK (trigger IN ('schedule', 'manual', 'backfill', 'replay')),
    status            text NOT NULL DEFAULT 'running' CHECK (status IN ('running', 'success', 'failed')),
    git_sha           text,
    ci_run_url        text,
    rows_fetched      integer NOT NULL DEFAULT 0,
    rows_inserted     integer NOT NULL DEFAULT 0,
    rows_quarantined  integer NOT NULL DEFAULT 0,
    error_message     text
);

CREATE INDEX pipeline_runs_started_at_idx ON ops.pipeline_runs (started_at);

-- One row per API call: which window was asked for, where the raw response
-- was saved, and how many rows it gave.
CREATE TABLE ops.ingest_batches (
    batch_id          bigserial PRIMARY KEY,
    run_id            bigint NOT NULL REFERENCES ops.pipeline_runs (run_id),
    source            text NOT NULL,
    window_start      timestamptz,
    window_end        timestamptz,
    raw_key           text,
    raw_sha256        text,
    http_status       integer,
    rows_fetched      integer NOT NULL DEFAULT 0,
    rows_inserted     integer NOT NULL DEFAULT 0,
    rows_quarantined  integer NOT NULL DEFAULT 0,
    created_at        timestamptz NOT NULL DEFAULT now()
);

CREATE INDEX ingest_batches_run_idx ON ops.ingest_batches (run_id);
CREATE INDEX ingest_batches_source_created_idx ON ops.ingest_batches (source, created_at);

-- Records that could not be loaded, with the reason. Nothing is dropped silently.
CREATE TABLE ops.quarantine (
    id              bigserial PRIMARY KEY,
    batch_id        bigint NOT NULL REFERENCES ops.ingest_batches (batch_id),
    source          text NOT NULL,
    reason          text NOT NULL,
    record          jsonb NOT NULL,
    quarantined_at  timestamptz NOT NULL DEFAULT now()
);

CREATE INDEX quarantine_quarantined_at_idx ON ops.quarantine (quarantined_at);

-- How far each source has been loaded. The next run starts from here, minus
-- a look-back, so late revisions are caught.
CREATE TABLE ops.watermarks (
    source      text PRIMARY KEY,
    high_water  timestamptz NOT NULL,
    updated_at  timestamptz NOT NULL DEFAULT now()
);
