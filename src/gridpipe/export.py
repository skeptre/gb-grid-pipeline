"""Data files for the public dashboard (site/data/*.json).

The files hold only what the gold models publish: daily and half-hourly
numbers, never bronze rows, quarantined records, raw responses or anything
about the server. They are read in ONE transaction (REPEATABLE READ, READ ONLY,
60 s statement timeout), so the files describe the same moment.

Format: one JSON object per file, column oriented:
    {"generated_at": ..., "columns": [...], "rows": [[...]], "attribution": [...], "changes": "..."}
Every file carries its own licence text, because a file can be fetched on its own.
The 90-day window starts at UK midnight of (UK today - 89 days), worked out here
per date (not "now minus 89 x 24 h"), so a clock change cannot cut a period off.
"""
from __future__ import annotations

import json
import shutil
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any

import psycopg

from gridpipe.status import attribution
from gridpipe.timeutil import LONDON, london_midnight_utc, periods_in_day, to_utc_z

SCHEMA_VERSION = 1
WINDOW_DAYS = 90
STATEMENT_TIMEOUT = '60s'
CATEGORIES = ('database', 'timeout', 'io', 'other')

# Positions in status.attribution(): BMRS, carbon (CC BY 4.0, "changes were made"),
# NESO open data licence, "independent project, not endorsed".
_BMRS, _CARBON, _NESO, _INDEPENDENT = 0, 1, 2, 3

_DAILY = (
    'settlement_date', 'periods_present', 'periods_expected', 'is_complete', 'generated_mwh',
    'wind_share_pct', 'renewable_share_pct', 'peak_demand_mw', 'min_demand_mw',
    'avg_gb_carbon_gco2_kwh', 'seconds_outside_operational_limits',
)
_WIND = ('forecast_for_date', 'horizon_bucket', 'forecasts', 'mae_mw', 'bias_mw')
_CARBON_DAILY = (
    'forecast_date', 'region_id', 'avg_gco2_kwh', 'min_gco2_kwh', 'max_gco2_kwh', 'half_hours',
)
_HALF_HOURLY = (
    'settlement_date', 'settlement_period', 'start_time', 'demand_mw', 'total_generation_mw',
    'wind_mw', 'gas_mw', 'nuclear_mw', 'renewable_mw', 'net_imports_mw', 'pumped_storage_mw',
    'wind_share_pct', 'renewable_share_pct', 'gb_carbon_gco2_kwh',
)
_FREQUENCY = (
    'period_start', 'min_hz', 'max_hz', 'avg_hz', 'readings',
    'seconds_outside_operational_limits',
)


def _select(columns: tuple[str, ...], table: str, where: str, order: str) -> str:
    # `COLLATE "C"` on the text sort key: the order must not depend on the database's locale.
    return f'SELECT {", ".join(columns)} FROM {table}{where} ORDER BY {order}'


_HALF_HOURLY_SELECT = ', '.join(f'g.{c}' for c in _HALF_HOURLY[:-1])
_HALF_HOURLY_FROM = 'FROM gold.gold_generation_halfhourly AS g'

# Every query the export runs. Dates and times are parameters worked out in Python.
QUERIES: dict[str, str] = {
    'daily_summary': _select(_DAILY, 'gold.gold_daily_summary', '', 'settlement_date'),
    'wind_forecast_error': _select(
        _WIND, 'gold.gold_wind_forecast_error', '',
        'forecast_for_date, horizon_bucket COLLATE "C"'),
    'carbon_regional_daily': _select(
        _CARBON_DAILY, 'gold.gold_carbon_regional_daily', '', 'forecast_date, region_id'),
    'halfhourly': (
        f'SELECT {_HALF_HOURLY_SELECT}, c.forecast_gco2_kwh {_HALF_HOURLY_FROM} '
        'LEFT JOIN silver.silver_carbon_regional AS c '
        'ON c.region_id = 18 AND c.period_start = g.start_time '
        'WHERE g.settlement_date >= %(first_day)s ORDER BY g.settlement_date, g.settlement_period'
    ),
    # The same, when the silver carbon table does not exist yet.
    'halfhourly_without_carbon': (
        f'SELECT {_HALF_HOURLY_SELECT}, NULL::integer {_HALF_HOURLY_FROM} '
        'WHERE g.settlement_date >= %(first_day)s ORDER BY g.settlement_date, g.settlement_period'
    ),
    'frequency': _select(
        _FREQUENCY, 'gold.gold_frequency_halfhourly', ' WHERE period_start >= %(start_utc)s',
        'period_start'),
    'regions': (
        'SELECT region_id, max(region_name), bool_or(is_aggregate) '
        'FROM gold.gold_carbon_regional_daily GROUP BY region_id ORDER BY region_id'
    ),
}


@dataclass(frozen=True)
class FileSpec:
    name: str
    query: str
    table: str
    columns: tuple[str, ...]
    covers: str  # the column that says which period the rows cover (sorted by it)
    sources: tuple[str, ...]  # names from gridpipe.status.SOURCES
    changes: str
    credits: tuple[int, ...]  # positions in status.attribution()


FILES: tuple[FileSpec, ...] = (
    FileSpec(
        'daily_summary.json', 'daily_summary', 'gold.gold_daily_summary', _DAILY,
        'settlement_date', ('fuelhh', 'demand', 'freq', 'carbon_regional'),
        'Daily totals, shares, peak and lowest demand, and daily averages, calculated from '
        'half-hourly generation and demand data and half-hourly carbon intensity forecasts.',
        (_BMRS, _CARBON, _NESO, _INDEPENDENT),
    ),
    FileSpec(
        'wind_forecast_error_daily.json', 'wind_forecast_error', 'gold.gold_wind_forecast_error',
        _WIND, 'forecast_for_date', ('windfor', 'fuelhh'),
        'Hourly wind forecasts compared with metered wind output: daily mean absolute error '
        'and mean error, grouped by how far ahead the forecast was made.',
        (_BMRS, _INDEPENDENT),
    ),
    FileSpec(
        'carbon_regional_daily.json', 'carbon_regional_daily',
        'gold.gold_carbon_regional_daily', _CARBON_DAILY, 'forecast_date', ('carbon_regional',),
        'Daily averages, minimums and maximums of half-hourly regional carbon intensity '
        'forecasts.',
        (_CARBON, _NESO, _INDEPENDENT),
    ),
    FileSpec(
        'halfhourly_90d.json', 'halfhourly', 'gold.gold_generation_halfhourly', _HALF_HOURLY,
        'start_time', ('fuelhh', 'demand', 'carbon_regional'),
        'Half-hourly generation added up by fuel group, shares calculated, and the GB carbon '
        'intensity forecast matched to each half hour.',
        (_BMRS, _CARBON, _NESO, _INDEPENDENT),
    ),
    FileSpec(
        'frequency_halfhourly_90d.json', 'frequency', 'gold.gold_frequency_halfhourly',
        _FREQUENCY, 'period_start', ('freq',),
        'Readings taken every 15 seconds, summarised per half hour: lowest, highest and mean, '
        'the number of readings, and seconds outside 49.8 to 50.2 Hz.',
        (_BMRS, _INDEPENDENT),
    ),
)

META_CHANGES = 'This file describes the other data files. It holds no data values.'


def window_bounds(now: datetime) -> tuple[date, date, datetime]:
    """(UK today, first day of the 90-day window, UTC start of that day).

    Each bound is worked out for its own date, because a UK day is 23, 24 or 25 hours
    long: UK midnight is not "today's midnight minus a number of days".
    """
    uk_today = now.astimezone(LONDON).date()
    first_day = uk_today - timedelta(days=WINDOW_DAYS - 1)
    return uk_today, first_day, london_midnight_utc(first_day)


def category(exc: BaseException) -> str:
    """'timeout', 'database', 'io' or 'other': the only thing about an error that is published."""
    if isinstance(exc, psycopg.errors.QueryCanceled):
        return 'timeout'
    if isinstance(exc, psycopg.Error):
        return 'database'
    if isinstance(exc, OSError):
        return 'io'
    return 'other'


def _value(value: Any) -> Any:
    """One database value as plain JSON. NaN and infinity have no JSON form: they become null."""
    if value is None or isinstance(value, bool | int | str):
        return value
    if isinstance(value, Decimal):
        if not value.is_finite():
            return None
        if value == value.to_integral_value() and value.as_tuple().exponent >= 0:
            return int(value)
        return float(value)
    if isinstance(value, float):
        return value if value - value == 0 else None
    if isinstance(value, datetime):
        return to_utc_z(value)
    if isinstance(value, date):
        return value.isoformat()
    raise TypeError(f'no JSON form for {type(value).__name__}')


def _exists(cur, table: str) -> bool:
    cur.execute('SELECT to_regclass(%s) IS NOT NULL', (table,))
    return cur.fetchone()[0]


def _rows(cur, query: str, params: dict) -> list[list]:
    cur.execute(query, params)
    return [[_value(v) for v in row] for row in cur.fetchall()]


def _credits(year: int, positions: tuple[int, ...]) -> list[dict]:
    all_credits = attribution(year)
    return [all_credits[i] for i in positions]


def _days(daily: list[list], uk_today: date) -> dict:
    """Which days exist, which are incomplete, and which are missing (from the daily rows)."""
    today = uk_today.isoformat()
    by_date = {row[0]: row for row in daily}
    finished = sorted(d for d in by_date if d < today)
    incomplete = [
        {'date': row[0], 'periods_present': row[1], 'periods_expected': row[2]}
        for row in daily if row[3] is False and row[0] < today
    ]
    missing: list[str] = []
    if daily:
        day = date.fromisoformat(daily[0][0])
        while day < uk_today:
            if day.isoformat() not in by_date:
                missing.append(day.isoformat())
            day += timedelta(days=1)
    row = by_date.get(today)
    return {
        'first': daily[0][0] if daily else None,
        'last_finished': finished[-1] if finished else None,
        'today': {
            'date': today,
            'periods_present': row[1] if row else 0,
            'periods_expected': periods_in_day(uk_today),
        },
        'incomplete': incomplete,
        'missing': missing,
    }


def build_export(conn: psycopg.Connection, now: datetime) -> dict[str, dict]:
    """{file name: content}, meta.json included. `conn` must be in autocommit mode.

    A missing table gives no rows and `missing: true` for that file. Any other
    database error is raised (see category()); the transaction is always ended.
    """
    uk_today, first_day, start_utc = window_bounds(now)
    params = {'first_day': first_day, 'start_utc': start_utc}
    generated_at = to_utc_z(now)
    credits_year = now.year

    conn.execute('BEGIN ISOLATION LEVEL REPEATABLE READ READ ONLY')
    try:
        cur = conn.cursor()
        cur.execute("SELECT set_config('statement_timeout', %s, true)", (STATEMENT_TIMEOUT,))
        files: dict[str, dict] = {}
        listing: list[dict] = []
        present_carbon = _exists(cur, 'silver.silver_carbon_regional')
        daily: list[list] = []
        for spec in FILES:
            missing = not _exists(cur, spec.table)
            query = spec.query
            if query == 'halfhourly' and not present_carbon:
                query = 'halfhourly_without_carbon'
            rows = [] if missing else _rows(cur, QUERIES[query], params)
            if spec.name == 'daily_summary.json':
                daily = rows
            at = spec.columns.index(spec.covers)
            files[spec.name] = {
                'generated_at': generated_at,
                'columns': list(spec.columns),
                'rows': rows,
                'attribution': _credits(credits_year, spec.credits),
                'changes': spec.changes,
            }
            listing.append({
                'name': spec.name,
                'rows': len(rows),
                'covers': {'from': rows[0][at] if rows else None,
                           'to': rows[-1][at] if rows else None},
                'sources': list(spec.sources),
                'changes': spec.changes,
                'missing': missing,
            })
        regions = []
        if _exists(cur, 'gold.gold_carbon_regional_daily'):
            regions = [
                {'id': r[0], 'name': r[1], 'is_aggregate': r[2]}
                for r in _rows(cur, QUERIES['regions'], params)
            ]
    finally:
        try:
            conn.execute('ROLLBACK')  # read only: there is nothing to commit
        except psycopg.Error:
            pass  # the connection is gone; the original error is the one to report

    files['meta.json'] = {
        'schema_version': SCHEMA_VERSION,
        'generated_at': generated_at,
        'window': {'halfhourly_days': WINDOW_DAYS, 'from': first_day.isoformat(),
                   'to': uk_today.isoformat()},
        'days': _days(daily, uk_today),
        'regions': regions,
        'files': listing,
        'export_error': None,
        'attribution': _credits(credits_year, (_BMRS, _CARBON, _NESO, _INDEPENDENT)),
        'changes': META_CHANGES,
    }
    return files


def error_files(error_category: str, now: datetime) -> dict[str, dict]:
    """Only meta.json, saying the export failed. The category is one of CATEGORIES."""
    if error_category not in CATEGORIES:
        error_category = 'other'
    return {'meta.json': {
        'schema_version': SCHEMA_VERSION,
        'generated_at': to_utc_z(now.astimezone(UTC)),
        'files': [],
        'export_error': error_category,
        'attribution': _credits(now.year, (_BMRS, _CARBON, _NESO, _INDEPENDENT)),
        'changes': META_CHANGES,
    }}


def serialise(files: dict[str, dict]) -> dict[str, str]:
    """File name -> compact JSON text. NaN was turned into null already; this refuses any left."""
    return {
        name: json.dumps(content, separators=(',', ':'), allow_nan=False, ensure_ascii=False)
        + '\n'
        for name, content in files.items()
    }


def write_files(data_dir: Path, files: dict[str, dict]) -> None:
    texts = serialise(files)  # all of it first: an unserialisable value writes nothing
    data_dir = Path(data_dir)
    data_dir.mkdir(parents=True, exist_ok=True)
    for name, text in texts.items():
        (data_dir / name).write_text(text, encoding='utf-8')


def remove_files(data_dir: Path) -> None:
    shutil.rmtree(data_dir, ignore_errors=True)
