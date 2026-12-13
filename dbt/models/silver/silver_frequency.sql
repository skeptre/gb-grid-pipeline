{{ config(
    materialized='incremental',
    incremental_strategy='delete+insert',
    unique_key=['measurement_time'],
    indexes=[{'columns': ['measurement_time'], 'unique': True}],
) }}

-- Grid frequency, one reading every 15 seconds.
select
    measurement_time,
    frequency_hz,
    id as _bronze_id,
    ingested_at as _ingested_at
from ({{ latest_version(source('bronze', 'elexon_freq'), ['measurement_time']) }}) as latest
