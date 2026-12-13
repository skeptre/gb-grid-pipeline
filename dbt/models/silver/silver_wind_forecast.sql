{{ config(
    materialized='incremental',
    incremental_strategy='delete+insert',
    unique_key=['publish_time', 'start_time'],
    indexes=[
        {'columns': ['publish_time', 'start_time'], 'unique': True},
        {'columns': ['start_time']},
    ],
) }}

-- Every wind forecast ever published, one row per (publish, hour).
-- horizon_hours: how far ahead the forecast was made.
select
    publish_time,
    start_time,
    generation_mw,
    round(extract(epoch from (start_time - publish_time)) / 3600.0, 2) as horizon_hours,
    id as _bronze_id,
    ingested_at as _ingested_at
from ({{ latest_version(source('bronze', 'elexon_windfor'),
                        ['publish_time', 'start_time']) }}) as latest
