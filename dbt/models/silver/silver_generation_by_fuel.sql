{{ config(
    materialized='incremental',
    incremental_strategy='delete+insert',
    unique_key=['settlement_date', 'settlement_period', 'fuel_type'],
    indexes=[{'columns': ['settlement_date', 'settlement_period', 'fuel_type'], 'unique': True}],
) }}

-- Latest version of each half-hour x fuel type figure.
select
    settlement_date,
    settlement_period,
    fuel_type,
    generation_mw,
    start_time,
    publish_time,
    id as _bronze_id,
    ingested_at as _ingested_at
from ({{ latest_version(source('bronze', 'elexon_fuelhh'),
                        ['settlement_date', 'settlement_period', 'fuel_type']) }}) as latest
