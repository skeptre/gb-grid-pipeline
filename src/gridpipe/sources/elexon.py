"""The four Elexon Insights datasets.

Base URL: https://data.elexon.co.uk/bmrs/api/v1 (no key). Every call adds
format=json. Settlement-date endpoints take UK local dates, inclusive.
"""
from __future__ import annotations

from datetime import timedelta

from gridpipe.sources.base import (
    RecordError,
    Source,
    check_period,
    elexon_records,
    read_date,
    read_float,
    read_int,
    read_str,
    read_utc,
)
from gridpipe.timeutil import Window, london_dates, to_utc_z

# Grid frequency is held near 50 Hz. Anything outside 45-55 Hz is not a
# reading of a working grid, so it is treated as bad data.
FREQUENCY_MIN_HZ = 45.0
FREQUENCY_MAX_HZ = 55.0


def _settlement_dates(window: Window) -> dict[str, str]:
    dates = london_dates(window.start, window.end)
    return {
        'settlementDateFrom': dates[0].isoformat(),
        'settlementDateTo': dates[-1].isoformat(),
        'format': 'json',
    }


# ------------------------------------------------------------------ FUELHH
# Half-hourly generation by fuel type, in MW. Interconnectors (INT*) and
# pumped storage (PS) are negative when power flows out, which is normal.


def _fuelhh_request(window: Window) -> tuple[str, dict[str, str]]:
    return '/datasets/FUELHH', _settlement_dates(window)


def _fuelhh_record(record: dict) -> dict:
    settlement_date = read_date(record, 'settlementDate')
    period = read_int(record, 'settlementPeriod')
    start_time = read_utc(record, 'startTime')
    row = {
        'settlement_date': settlement_date,
        'settlement_period': period,
        'fuel_type': read_str(record, 'fuelType'),
        'generation_mw': read_int(record, 'generation'),
        'start_time': start_time,
        'publish_time': read_utc(record, 'publishTime', required=False),
    }
    check_period(settlement_date, period, start_time)
    return row


FUELHH = Source(
    name='fuelhh',
    api='elexon',
    table='bronze.elexon_fuelhh',
    key_columns=('settlement_date', 'settlement_period', 'fuel_type'),
    value_columns=('generation_mw', 'start_time'),
    extra_columns=('publish_time',),
    max_chunk=timedelta(days=7),
    lookback=timedelta(days=7),  # late revisions: look again at the last week every run
    horizon=timedelta(0),
    build_request=_fuelhh_request,
    extract_records=elexon_records,
    parse_record=_fuelhh_record,
    progress_column='start_time',
)


# ------------------------------------------------------------------ demand
# Initial demand outturn: INDO (national) and ITSDO (transmission system),
# in MW. A value can be missing for the newest period; that is not an error.


def _demand_request(window: Window) -> tuple[str, dict[str, str]]:
    return '/demand/outturn', _settlement_dates(window)


def _demand_record(record: dict) -> dict:
    settlement_date = read_date(record, 'settlementDate')
    period = read_int(record, 'settlementPeriod')
    start_time = read_utc(record, 'startTime')
    row = {
        'settlement_date': settlement_date,
        'settlement_period': period,
        'initial_demand_outturn_mw': read_int(record, 'initialDemandOutturn', required=False),
        'initial_transmission_demand_outturn_mw': read_int(
            record, 'initialTransmissionSystemDemandOutturn', required=False
        ),
        'start_time': start_time,
        'publish_time': read_utc(record, 'publishTime', required=False),
    }
    check_period(settlement_date, period, start_time)
    return row


DEMAND = Source(
    name='demand',
    api='elexon',
    table='bronze.elexon_demand',
    key_columns=('settlement_date', 'settlement_period'),
    value_columns=(
        'initial_demand_outturn_mw',
        'initial_transmission_demand_outturn_mw',
        'start_time',
    ),
    extra_columns=('publish_time',),
    max_chunk=timedelta(days=7),
    lookback=timedelta(days=7),  # late revisions: look again at the last week every run
    horizon=timedelta(0),
    build_request=_demand_request,
    extract_records=elexon_records,
    parse_record=_demand_record,
    progress_column='start_time',
)


# ----------------------------------------------------------------- WINDFOR
# Wind generation forecast, hourly, in MW. Published several times a day.
# Every publish is kept, so forecasts can be compared with what happened.


def _windfor_request(window: Window) -> tuple[str, dict[str, str]]:
    return '/datasets/WINDFOR', {
        'publishDateTimeFrom': to_utc_z(window.start),
        'publishDateTimeTo': to_utc_z(window.end),
        'format': 'json',
    }


def _windfor_record(record: dict) -> dict:
    return {
        'publish_time': read_utc(record, 'publishTime'),
        'start_time': read_utc(record, 'startTime'),
        'generation_mw': read_int(record, 'generation'),
    }


WINDFOR = Source(
    name='windfor',
    api='elexon',
    table='bronze.elexon_windfor',
    key_columns=('publish_time', 'start_time'),
    value_columns=('generation_mw',),
    extra_columns=(),
    max_chunk=timedelta(days=7),
    lookback=timedelta(hours=24),
    horizon=timedelta(0),
    build_request=_windfor_request,
    extract_records=elexon_records,
    parse_record=_windfor_record,
    progress_column='publish_time',
)


# -------------------------------------------------------------------- FREQ
# Grid frequency every 15 seconds, in Hz. The API returns newest first.


def _freq_request(window: Window) -> tuple[str, dict[str, str]]:
    return '/datasets/FREQ', {
        'measurementDateTimeFrom': to_utc_z(window.start),
        'measurementDateTimeTo': to_utc_z(window.end),
        'format': 'json',
    }


def _freq_record(record: dict) -> dict:
    frequency = read_float(record, 'frequency')
    if not FREQUENCY_MIN_HZ <= frequency <= FREQUENCY_MAX_HZ:
        raise RecordError('implausible_value:frequency_hz')
    return {
        'measurement_time': read_utc(record, 'measurementTime'),
        'frequency_hz': frequency,
    }


FREQ = Source(
    name='freq',
    api='elexon',
    table='bronze.elexon_freq',
    key_columns=('measurement_time',),
    value_columns=('frequency_hz',),
    extra_columns=(),
    max_chunk=timedelta(days=1),
    lookback=timedelta(hours=1),
    horizon=timedelta(0),
    build_request=_freq_request,
    extract_records=elexon_records,
    parse_record=_freq_record,
    progress_column='measurement_time',
)
