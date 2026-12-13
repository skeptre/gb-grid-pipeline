-- History of every dbt data test and unit test result, one row per test per
-- run, so the status page can show a pass rate over time.

CREATE TABLE ops.dbt_test_results (
    id                 bigserial PRIMARY KEY,
    run_id             bigint REFERENCES ops.pipeline_runs (run_id),
    invocation_id      text NOT NULL,
    unique_id          text NOT NULL,
    resource_type      text NOT NULL,   -- 'test' or 'unit_test'
    status             text NOT NULL,   -- pass, warn, fail, error, skipped
    failures           integer,
    message            text,
    execution_seconds  numeric(10, 3),
    ran_at             timestamptz NOT NULL,
    UNIQUE (invocation_id, unique_id)
);

CREATE INDEX dbt_test_results_ran_at_idx ON ops.dbt_test_results (ran_at);
