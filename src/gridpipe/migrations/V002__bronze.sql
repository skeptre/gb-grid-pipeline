-- Bronze: the API data as it arrived, one table per source.
--
-- Each table is a log of versions. record_hash is a hash of the row's values.
-- The UNIQUE constraint on (key, record_hash) means:
--   * the same figure fetched again is not stored again (re-runs change nothing)
--   * a revised figure has a new hash, so it is stored as a new row
-- Silver (dbt) then keeps the latest version of each key.

CREATE SCHEMA IF NOT EXISTS bronze;

CREATE TABLE bronze.elexon_fuelhh (
    id                 bigserial PRIMARY KEY,
    batch_id           bigint NOT NULL REFERENCES ops.ingest_batches (batch_id),
    ingested_at        timestamptz NOT NULL DEFAULT now(),
    record_hash        bytea NOT NULL,
    settlement_date    date NOT NULL,
    settlement_period  smallint NOT NULL,
    fuel_type          text NOT NULL,
    generation_mw      integer NOT NULL,
    start_time         timestamptz NOT NULL,
    publish_time       timestamptz,
    UNIQUE (settlement_date, settlement_period, fuel_type, record_hash)
);

CREATE TABLE bronze.elexon_demand (
    id                                      bigserial PRIMARY KEY,
    batch_id                                bigint NOT NULL REFERENCES ops.ingest_batches (batch_id),
    ingested_at                             timestamptz NOT NULL DEFAULT now(),
    record_hash                             bytea NOT NULL,
    settlement_date                         date NOT NULL,
    settlement_period                       smallint NOT NULL,
    initial_demand_outturn_mw               integer,
    initial_transmission_demand_outturn_mw  integer,
    start_time                              timestamptz NOT NULL,
    publish_time                            timestamptz,
    UNIQUE (settlement_date, settlement_period, record_hash)
);

CREATE TABLE bronze.elexon_windfor (
    id             bigserial PRIMARY KEY,
    batch_id       bigint NOT NULL REFERENCES ops.ingest_batches (batch_id),
    ingested_at    timestamptz NOT NULL DEFAULT now(),
    record_hash    bytea NOT NULL,
    publish_time   timestamptz NOT NULL,
    start_time     timestamptz NOT NULL,
    generation_mw  integer NOT NULL,
    UNIQUE (publish_time, start_time, record_hash)
);

CREATE TABLE bronze.elexon_freq (
    id                bigserial PRIMARY KEY,
    batch_id          bigint NOT NULL REFERENCES ops.ingest_batches (batch_id),
    ingested_at       timestamptz NOT NULL DEFAULT now(),
    record_hash       bytea NOT NULL,
    measurement_time  timestamptz NOT NULL,
    frequency_hz      numeric(6, 3) NOT NULL,
    UNIQUE (measurement_time, record_hash)
);

CREATE TABLE bronze.carbon_regional (
    id                 bigserial PRIMARY KEY,
    batch_id           bigint NOT NULL REFERENCES ops.ingest_batches (batch_id),
    ingested_at        timestamptz NOT NULL DEFAULT now(),
    record_hash        bytea NOT NULL,
    region_id          smallint NOT NULL,
    period_start       timestamptz NOT NULL,
    period_end         timestamptz NOT NULL,
    forecast_gco2_kwh  integer,
    intensity_index    text,
    generation_mix     jsonb NOT NULL,
    region_short_name  text NOT NULL,
    dno_region         text,
    UNIQUE (region_id, period_start, record_hash)
);

-- dbt source freshness and the status page ask "when did data last arrive?"
CREATE INDEX elexon_fuelhh_ingested_at_idx ON bronze.elexon_fuelhh (ingested_at);
CREATE INDEX elexon_demand_ingested_at_idx ON bronze.elexon_demand (ingested_at);
CREATE INDEX elexon_windfor_ingested_at_idx ON bronze.elexon_windfor (ingested_at);
CREATE INDEX elexon_freq_ingested_at_idx ON bronze.elexon_freq (ingested_at);
CREATE INDEX carbon_regional_ingested_at_idx ON bronze.carbon_regional (ingested_at);
