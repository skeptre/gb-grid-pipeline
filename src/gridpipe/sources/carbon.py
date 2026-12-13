"""NESO Carbon Intensity API: regional forecast (beta endpoint).

Base URL: https://api.carbonintensity.org.uk (no key, CC BY 4.0).

`/regional/intensity/{from}/{to}` returns one entry per half hour, each with
18 regions: 1-14 are the distribution network areas, 15 England, 16 Scotland,
17 Wales, 18 GB. Regional data has a forecast but no measured "actual".
Forecasts change as the time gets closer, and each change is kept.
"""
from __future__ import annotations

from datetime import timedelta
from typing import Any

from gridpipe.sources.base import (
    PayloadError,
    RecordError,
    Source,
    read_int,
    read_str,
    read_utc,
)
from gridpipe.timeutil import UTC, Window


def _minute(moment) -> str:
    return moment.astimezone(UTC).strftime('%Y-%m-%dT%H:%MZ')


def _request(window: Window) -> tuple[str, dict[str, str]]:
    return f'/regional/intensity/{_minute(window.start)}/{_minute(window.end)}', {}


def _records(payload: Any) -> list[dict]:
    """Flatten {"data": [{"from", "to", "regions": [...]}]} to one dict per region."""
    if not isinstance(payload, dict) or not isinstance(payload.get('data'), list):
        raise PayloadError('expected a JSON object with a "data" list')
    records = []
    for entry in payload['data']:
        if not isinstance(entry, dict):
            continue
        for region in entry.get('regions') or []:
            if isinstance(region, dict):
                records.append({'from': entry.get('from'), 'to': entry.get('to'), **region})
    return records


def _generation_mix(record: dict) -> list[dict]:
    mix = record.get('generationmix')
    if mix is None:
        return []
    if not isinstance(mix, list):
        raise RecordError('bad_type:generationmix')
    cleaned = []
    for item in mix:
        if not isinstance(item, dict) or not isinstance(item.get('fuel'), str):
            raise RecordError('bad_type:generationmix')
        perc = item.get('perc')
        if isinstance(perc, bool) or not isinstance(perc, int | float):
            raise RecordError('bad_type:generationmix')
        cleaned.append({'fuel': item['fuel'], 'perc': perc})
    # A stable order, so the same mix always gives the same hash.
    return sorted(cleaned, key=lambda item: item['fuel'])


def _record(record: dict) -> dict:
    intensity = record.get('intensity')
    if intensity is not None and not isinstance(intensity, dict):
        raise RecordError('bad_type:intensity')
    intensity = intensity or {}
    return {
        'region_id': read_int(record, 'regionid'),
        'period_start': read_utc(record, 'from'),
        'region_short_name': read_str(record, 'shortname'),
        'dno_region': read_str(record, 'dnoregion', required=False),
        'period_end': read_utc(record, 'to'),
        'forecast_gco2_kwh': read_int(intensity, 'forecast', required=False),
        'intensity_index': read_str(intensity, 'index', required=False),
        'generation_mix': _generation_mix(record),
    }


CARBON_REGIONAL = Source(
    name='carbon_regional',
    api='carbon',
    table='bronze.carbon_regional',
    key_columns=('region_id', 'period_start'),
    value_columns=('period_end', 'forecast_gco2_kwh', 'intensity_index', 'generation_mix'),
    extra_columns=('region_short_name', 'dno_region'),
    max_chunk=timedelta(days=1),
    lookback=timedelta(hours=2),
    deep_lookback=None,
    horizon=timedelta(hours=96),
    build_request=_request,
    extract_records=_records,
    parse_record=_record,
)
