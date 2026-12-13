{{ config(
    materialized='incremental',
    incremental_strategy='delete+insert',
    unique_key=['region_id', 'period_start'],
    indexes=[
        {'columns': ['region_id', 'period_start'], 'unique': True},
        {'columns': ['period_start']},
    ],
) }}

-- Latest forecast for each region and half hour.
-- Regions 1-14 are network areas; 15-18 are England, Scotland, Wales and GB.
select
    region_id,
    period_start,
    period_end,
    region_short_name as region_name,
    dno_region,
    region_id >= 15 as is_aggregate,
    forecast_gco2_kwh,
    intensity_index,
    generation_mix,
    id as _bronze_id,
    ingested_at as _ingested_at
from ({{ latest_version(source('bronze', 'carbon_regional'),
                        ['region_id', 'period_start']) }}) as latest
