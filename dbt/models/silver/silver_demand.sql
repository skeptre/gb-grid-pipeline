{{ config(
    materialized='incremental',
    incremental_strategy='delete+insert',
    unique_key=['settlement_date', 'settlement_period'],
    indexes=[{'columns': ['settlement_date', 'settlement_period'], 'unique': True}],
) }}

-- Latest version of each half-hour demand figure.
-- demand_mw = INDO (national demand), transmission_demand_mw = ITSDO.
select
    settlement_date,
    settlement_period,
    start_time,
    initial_demand_outturn_mw as demand_mw,
    initial_transmission_demand_outturn_mw as transmission_demand_mw,
    publish_time,
    id as _bronze_id,
    ingested_at as _ingested_at
from ({{ latest_version(source('bronze', 'elexon_demand'),
                        ['settlement_date', 'settlement_period']) }}) as latest
