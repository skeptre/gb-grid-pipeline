"""Test data shared by several test files: dbt in-process, synthetic UK days.

`summer_payloads` is small and fixed (used by the clock and look-back tests).
`build_days` makes many varied days (demand, many fuels, 18 carbon regions,
wind forecasts at four horizons, frequency) and builds the gold tables, for the
dashboard export tests and for the sample the Designer works from.
"""
from __future__ import annotations

import math
import os
import random
from contextlib import contextmanager
from datetime import UTC, date, datetime, timedelta
from pathlib import Path

from gridpipe.ingest import start_run
from gridpipe.load import load_batch
from gridpipe.sources import SOURCES
from gridpipe.timeutil import london_midnight_utc, period_start_utc, periods_in_day, to_utc_z

PROJECT = Path(__file__).resolve().parents[1] / 'dbt'
VARS = '{period_check_start: "2026-01-01", missing_day_check_days: 0}'
FETCHED = datetime(2026, 12, 10, 1, 0, tzinfo=UTC)

GOLD_MODELS = (
    '+gold_daily_summary', '+gold_carbon_regional_daily', '+gold_wind_forecast_error',
    '+gold_frequency_halfhourly', '+gold_generation_halfhourly',
)

REGIONS = (
    (1, 'Scottish Hydro Electric Power Distribution', 'North Scotland'),
    (2, 'SP Distribution', 'South Scotland'),
    (3, 'Electricity North West', 'North West England'),
    (4, 'NPG North East', 'North East England'),
    (5, 'NPG Yorkshire', 'Yorkshire'),
    (6, 'SP Manweb', 'North Wales & Merseyside'),
    (7, 'WPD South Wales', 'South Wales'),
    (8, 'WPD West Midlands', 'West Midlands'),
    (9, 'WPD East Midlands', 'East Midlands'),
    (10, 'UKPN East', 'East England'),
    (11, 'WPD South West', 'South West England'),
    (12, 'SSE South', 'South England'),
    (13, 'UKPN London', 'London'),
    (14, 'UKPN South East', 'South East England'),
    (15, 'England', 'England'),
    (16, 'Scotland', 'Scotland'),
    (17, 'Wales', 'Wales'),
    (18, 'GB', 'GB'),
)


def dbt_run(*args: str, vars: str = VARS):
    from dbt.cli.main import dbtRunner

    return dbtRunner().invoke(
        [*args, '--project-dir', str(PROJECT), '--profiles-dir', str(PROJECT), '--vars', vars,
         '--quiet']
    )


def _z(moment):
    return to_utc_z(moment)


def summer_payloads(first: date, days: int):
    """API-shaped data for `days` UK days from `first`: carbon region 18,
    WIND in every half hour, and an hourly wind forecast made 3 h ahead.
    Built here so the test does not depend on any file."""
    carbon, fuelhh, windfor = [], [], []
    for offset in range(days):
        day = first + timedelta(days=offset)
        for period in range(1, periods_in_day(day) + 1):
            start = period_start_utc(day, period)
            end = start + timedelta(minutes=30)
            carbon.append({
                'from': start.strftime('%Y-%m-%dT%H:%MZ'),
                'to': end.strftime('%Y-%m-%dT%H:%MZ'),
                'regions': [{
                    'regionid': 18, 'dnoregion': 'GB', 'shortname': 'GB',
                    'intensity': {'forecast': 100, 'index': 'low'}, 'generationmix': [],
                }],
            })
            fuelhh.append({
                'dataset': 'FUELHH', 'publishTime': _z(end), 'startTime': _z(start),
                'settlementDate': day.isoformat(), 'settlementPeriod': period,
                'fuelType': 'WIND', 'generation': 1000,
            })
        midnight = london_midnight_utc(day)
        for hour in range(periods_in_day(day) // 2):
            start = midnight + timedelta(hours=hour)
            windfor.append({
                'dataset': 'WINDFOR', 'publishTime': _z(start - timedelta(hours=3)),
                'startTime': _z(start), 'generation': 1100,
            })
    return {'data': carbon}, {'data': fuelhh}, {'data': windfor}


# ------------------------------------------------------------ many varied days

FORECAST_HORIZONS_H = (3, 9, 18, 30)  # one per horizon bucket of gold_wind_forecast_error


def synthetic_payloads(first: date, days: int, *, forecast_days: int = 0,
                       freq_per_period: int = 4, seed: int = 7,
                       gaps: dict[date, set[int] | None] | None = None) -> dict[str, dict]:
    """API-shaped payloads for `days` UK days from `first`, with daily and weather-like
    variation (the same seed gives the same data). Every value is made up.

    forecast_days: extra days after the last one that have only carbon forecasts.
    freq_per_period: frequency readings (15 s apart) at the start of each half hour.
    gaps: {day: periods that have no FUELHH, demand or frequency record}; None = the whole
        day. Carbon forecasts and wind forecasts are not affected.
    """
    gaps = gaps or {}
    rng = random.Random(seed)
    fuelhh, demand, windfor, freq, carbon = [], [], [], [], []
    for offset in range(days + forecast_days):
        day = first + timedelta(days=offset)
        windy = 0.15 + 0.85 * (0.5 + 0.5 * math.sin(offset / 3.1 + 1.0)) ** 1.5
        midnight = london_midnight_utc(day)
        count = periods_in_day(day)
        for period in range(1, count + 1):
            start = period_start_utc(day, period)
            end = start + timedelta(minutes=30)
            hour = (period - 1) / 2.0
            evening = math.exp(-((hour - 18.0) ** 2) / 8.0)
            daytime = math.exp(-((hour - 13.0) ** 2) / 18.0)
            load = 24000 + 9000 * evening + 6000 * daytime + rng.randint(-400, 400)
            wind = max(300.0, 14000 * windy + rng.randint(-900, 900))
            fuels = {
                'WIND': wind,
                'NUCLEAR': 4200 + rng.randint(-100, 100),
                'BIOMASS': 1800 + rng.randint(-120, 120),
                'NPSHYD': 350 + 150 * evening + rng.randint(-30, 30),
                'CCGT': max(500.0, load - wind - 4200 - 1800 - 350 - 2500 + rng.randint(-300, 300)),
                'OCGT': 10 + (400 if evening > 0.8 else 0),
                'OTHER': 300 + rng.randint(-20, 20),
                'COAL': 0,
                'INTFR': 1500 - 1000 * windy + rng.randint(-150, 150),
                'INTNED': 900 + rng.randint(-100, 100),
                'PS': -200 + 500 * evening,
            }
            published = _z(end)
            lost = day in gaps and (gaps[day] is None or period in gaps[day])
            if offset < days and not lost:
                for fuel, value in fuels.items():
                    fuelhh.append({
                        'dataset': 'FUELHH', 'publishTime': published, 'startTime': _z(start),
                        'settlementDate': day.isoformat(), 'settlementPeriod': period,
                        'fuelType': fuel, 'generation': int(value),
                    })
                demand.append({
                    'publishTime': published, 'startTime': _z(start),
                    'settlementDate': day.isoformat(), 'settlementPeriod': period,
                    'initialDemandOutturn': int(load),
                    'initialTransmissionSystemDemandOutturn': int(load - 4000),
                })
                for reading in range(freq_per_period):
                    moment = start + timedelta(seconds=15 * reading)
                    hz = 50.0 + rng.gauss(0, 0.04)
                    if rng.random() < 0.0008:  # a rare dip below the operational limit
                        hz = 49.7 + rng.random() * 0.08
                    freq.append({'dataset': 'FREQ', 'measurementTime': _z(moment),
                                 'frequency': round(hz, 3)})
            # Carbon: a regional forecast for every half hour, also for the forecast days.
            gb = max(20, 260 - 190 * (wind / 14000) + 40 * evening + rng.randint(-8, 8))
            regions = []
            for region_id, dno, short in REGIONS:
                value = max(0, int(gb * (0.35 + 1.2 * ((region_id * 7) % 11) / 11)
                                   if region_id != 18 else gb))
                regions.append({
                    'regionid': region_id, 'dnoregion': dno, 'shortname': short,
                    'intensity': {'forecast': value, 'index': 'moderate'},
                    'generationmix': [],
                })
            carbon.append({'from': start.strftime('%Y-%m-%dT%H:%MZ'),
                           'to': end.strftime('%Y-%m-%dT%H:%MZ'), 'regions': regions})
        if offset < days:
            for hour_index in range(count // 2):
                start = midnight + timedelta(hours=hour_index)
                for horizon in FORECAST_HORIZONS_H:
                    error = rng.gauss(0, 350 + 120 * horizon ** 0.5)
                    windfor.append({
                        'dataset': 'WINDFOR', 'publishTime': _z(start - timedelta(hours=horizon)),
                        'startTime': _z(start),
                        'generation': max(0, int(14000 * windy + error)),
                    })
    return {
        'fuelhh': {'data': fuelhh}, 'demand': {'data': demand}, 'windfor': {'data': windfor},
        'freq': {'data': freq}, 'carbon_regional': {'data': carbon},
    }


@contextmanager
def utc_session():
    """PGTZ=UTC while dbt runs, like CI and Azure (the local server is on Europe/London)."""
    saved = os.environ.get('PGTZ')
    os.environ['PGTZ'] = 'UTC'
    try:
        yield
    finally:
        if saved is None:
            del os.environ['PGTZ']
        else:
            os.environ['PGTZ'] = saved


def build_days(conn, first: date, days: int, *, forecast_days: int = 0,
               freq_per_period: int = 4, seed: int = 7,
               gaps: dict[date, set[int] | None] | None = None) -> None:
    """Load `days` synthetic UK days into bronze and build every gold table (PGTZ=UTC)."""
    payloads = synthetic_payloads(
        first, days, forecast_days=forecast_days, freq_per_period=freq_per_period, seed=seed,
        gaps=gaps,
    )
    run_id = start_run(conn, 'manual')
    for name, payload in payloads.items():
        source = SOURCES[name]
        load_batch(
            conn, source, run_id, None, f'{name}-synthetic', 'sha', 200,
            source.parse(payload), fetched_at=FETCHED,
        )
    with utc_session():
        assert dbt_run('seed').success
        for _ in range(2):  # the second run is the incremental one; no tests are run
            assert dbt_run('run', '--select', *GOLD_MODELS).success


# Column names and types of the five gold tables the dashboard export reads, as dbt makes them.
GOLD_TABLES = {
    'gold_daily_summary': (
        'settlement_date date, periods_present bigint, periods_expected integer, '
        'is_complete boolean, generated_mwh numeric, wind_share_pct numeric, '
        'renewable_share_pct numeric, peak_demand_mw integer, min_demand_mw integer, '
        'avg_gb_carbon_gco2_kwh numeric, seconds_outside_operational_limits bigint'
    ),
    'gold_wind_forecast_error': (
        'forecast_for_date date, horizon_bucket text, forecasts bigint, mae_mw numeric, '
        'bias_mw numeric'
    ),
    'gold_carbon_regional_daily': (
        'forecast_date date, region_id smallint, region_name text, is_aggregate boolean, '
        'avg_gco2_kwh numeric, min_gco2_kwh integer, max_gco2_kwh integer, half_hours bigint'
    ),
    'gold_generation_halfhourly': (
        'settlement_date date, settlement_period smallint, start_time timestamptz, '
        'total_generation_mw bigint, net_imports_mw bigint, pumped_storage_mw bigint, '
        'wind_mw bigint, nuclear_mw bigint, gas_mw bigint, renewable_mw bigint, '
        'renewable_share_pct numeric, wind_share_pct numeric, demand_mw integer, '
        'fuel_types_reported bigint'
    ),
    'gold_frequency_halfhourly': (
        'period_start timestamptz, min_hz numeric, max_hz numeric, '
        'avg_hz numeric, readings bigint, seconds_outside_operational_limits bigint'
    ),
}


def create_empty_gold(conn, *, only: tuple[str, ...] | None = None) -> None:
    """Empty gold tables with the same columns dbt makes (for tests with no dbt run)."""
    conn.execute('CREATE SCHEMA IF NOT EXISTS gold')
    for table, columns in GOLD_TABLES.items():
        if only is None or table in only:
            conn.execute(f'CREATE TABLE gold.{table} ({columns})')
