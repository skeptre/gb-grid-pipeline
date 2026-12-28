"""Build the public status page data (status.json) from the ops tables.

The page is public, so this only publishes counts, times and test names.
No raw records, no quarantined data, no server names, no error text: a failed
run shows only which part failed and a fixed category (gridpipe.errors).

The headline ("verdict") is decided here, in Python, so every rule has a test.
The page only adds one rule that needs the reader's clock: the page itself is
older than 2 hours.
"""
from __future__ import annotations

import json
import re
import shutil
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any

import psycopg
from psycopg import sql
from psycopg.rows import dict_row

from gridpipe.errors import CATEGORIES, SENTENCES
from gridpipe.timeutil import LONDON, parse_utc, periods_in_day

PAGE_DIR = Path(__file__).parent / 'status_page'
RECENT_RUNS = 48

BMRS_LICENCE = (
    'https://www.elexon.co.uk/bsc/data/balancing-mechanism-reporting-agent/'
    'copyright-licence-bmrs-data/'
)


CARBON_SITE = 'https://carbonintensity.org.uk/'
NESO_OPEN_LICENCE = 'https://www.neso.energy/data-portal/NESO-open-licence'


def attribution(year: int) -> list[dict]:
    """Credits the data licences ask for, with links to the licences and to the source.

    The carbon intensity API says it is licensed CC BY 4.0, which asks for the
    source, the licence and a note of changes. NESO's data portal lists the same data
    under the NESO Open Data Licence, so both are named.
    """
    return [
        {
            'text': f'Contains BMRS data © Elexon Limited copyright and database right {year}.',
            'licence': 'Licence to use BMRS open data',
            'url': BMRS_LICENCE,
            'source_url': None,
        },
        {
            'text': (
                'Carbon intensity forecasts: NESO Carbon Intensity API. '
                'Changes were made: the forecasts are matched to half hours and averaged by day.'
            ),
            'licence': 'CC BY 4.0',
            'url': 'https://creativecommons.org/licenses/by/4.0/',
            'source_url': CARBON_SITE,
        },
        {
            'text': 'Supported by National Energy SO Open Data.',
            'licence': 'NESO Open Data Licence',
            'url': NESO_OPEN_LICENCE,
            'source_url': None,
        },
        {
            'text': 'This is an independent project, not endorsed by Elexon or NESO.',
            'licence': None,
            'url': None,
            'source_url': None,
        },
    ]


# name -> (bronze table, column for "newest period", key columns)
SOURCES: dict[str, tuple[str, str, tuple[str, ...]]] = {
    'fuelhh': (
        'elexon_fuelhh', 'start_time', ('settlement_date', 'settlement_period', 'fuel_type')
    ),
    'demand': ('elexon_demand', 'start_time', ('settlement_date', 'settlement_period')),
    'windfor': ('elexon_windfor', 'publish_time', ('publish_time', 'start_time')),
    'freq': ('elexon_freq', 'measurement_time', ('measurement_time',)),
    'carbon_regional': ('carbon_regional', 'period_start', ('region_id', 'period_start')),
}


# name -> (label, what it is). The page shows these.
SOURCE_LABELS: dict[str, tuple[str, str]] = {
    'fuelhh': ('Generation by fuel type', 'Elexon FUELHH'),
    'demand': ('Demand outturn', 'Elexon INDO and ITSDO'),
    'windfor': ('Wind forecasts', 'Elexon WINDFOR'),
    'freq': ('Grid frequency', 'Elexon FREQ, every 15 s'),
    'carbon_regional': ('Regional carbon intensity', 'NESO forecast, 18 regions'),
}

# name -> (warn after, error after), in hours without new rows. These are the limits
# in dbt/models/sources.yml (dbt's `source freshness`). They are copied here because the
# package and the Docker image do not carry dbt/. A test compares the two and fails
# when they differ. An error limit of None means the source only warns: it is never
# 'stale', so it never fails a run or turns the page red.
FRESHNESS_HOURS: dict[str, tuple[int, int | None]] = {
    'fuelhh': (2, 6),
    'demand': (2, 6),
    'windfor': (6, 12),
    'freq': (2, 6),
    # NESO's beta service can stop publishing for days while every request succeeds
    # (17-22 Dec 2026). We cannot fix that, so a pause is a warning, not a failure.
    'carbon_regional': (2, None),
}

WARN_ONLY_NOTE = "This source only warns: NESO's beta service sometimes pauses."



def freshness(name: str, last_new_rows_at: datetime | None, now: datetime) -> str:
    """'fresh', 'late' (past the warn limit) or 'stale' (past the error limit, or no rows).

    The limits are strict, as in dbt: exactly 2 hours old is still fresh. A warn-only
    source (no error limit) is at worst 'late', with no rows too, as in dbt.
    """
    warn_after, error_after = FRESHNESS_HOURS[name]
    if last_new_rows_at is None:
        return 'stale' if error_after is not None else 'late'
    age = now - last_new_rows_at
    if error_after is not None and age > timedelta(hours=error_after):
        return 'stale'
    if age > timedelta(hours=warn_after):
        return 'late'
    return 'fresh'


def _json_value(value: Any) -> Any:
    if isinstance(value, datetime):
        return value.astimezone(UTC).strftime('%Y-%m-%dT%H:%M:%SZ')
    if isinstance(value, date):
        return value.isoformat()
    if isinstance(value, Decimal):
        return float(value)
    return value


def _clean(record: dict | None) -> dict | None:
    if record is None:
        return None
    return {key: _json_value(value) for key, value in record.items()}


# `<part> [<category>]: ` at the start of each part of a run's error_message.
_PROBLEM_TAG = re.compile(r'(?:^|; )([a-z_]+) \[([a-z_]+)\]: ')
_PARTS = (*SOURCES, 'run', 'forced')


def problems(error_message: str | None) -> list[dict]:
    """Which parts of a run failed, and why, from the run's error_message.

    Only known parts and known categories come out, in order and without repeats,
    so no error text can reach the public page. A message without tags (a row from
    before the tags existed) is `run` / `other`.
    """
    if not error_message:
        return []
    found: list[dict] = []
    for part, category in _PROBLEM_TAG.findall(error_message):
        item = {'part': part, 'category': category}
        if part in _PARTS and category in CATEGORIES and item not in found:
            found.append(item)
    return found or [{'part': 'run', 'category': 'other'}]


def _last_run(cur) -> dict | None:
    cur.execute(
        """
        SELECT run_id, status, trigger, started_at, finished_at,
               round(extract(epoch FROM finished_at - started_at)) AS duration_s,
               rows_fetched, rows_inserted, rows_quarantined, ci_run_url, error_message
        FROM ops.pipeline_runs
        WHERE trigger IN ('schedule', 'manual')
        ORDER BY started_at DESC, run_id DESC
        LIMIT 1
        """
    )
    run = cur.fetchone()
    if run:
        run['problems'] = problems(run.pop('error_message'))
    return _clean(run)


def _recent_runs(cur) -> list[dict]:
    cur.execute(
        """
        SELECT run_id, started_at, status, trigger
        FROM ops.pipeline_runs
        WHERE trigger IN ('schedule', 'manual')
        ORDER BY started_at DESC, run_id DESC
        LIMIT %s
        """,
        (RECENT_RUNS,),
    )
    return [_clean(row) for row in reversed(cur.fetchall())]


def _source(
    cur, now: datetime, name: str, table: str, time_column: str, key: tuple[str, ...]
) -> dict:
    relation = sql.Identifier('bronze', table)
    cur.execute(
        sql.SQL(
            """
            SELECT max({time_column}) AS newest_period,
                   max(ingested_at) AS last_new_rows_at,
                   count(*) FILTER (WHERE ingested_at > %s - interval '24 hours') AS rows_24h
            FROM {relation}
            """
        ).format(time_column=sql.Identifier(time_column), relation=relation),
        (now,),
    )
    summary = cur.fetchone()
    # A key with a new version in the last 7 days, and an older version before it.
    matches = sql.SQL(' AND ').join(
        sql.SQL('o.{c} = b.{c}').format(c=sql.Identifier(column)) for column in key
    )
    columns = sql.SQL(', ').join(sql.SQL('b.{}').format(sql.Identifier(c)) for c in key)
    cur.execute(
        sql.SQL(
            """
            SELECT count(DISTINCT ({columns})) AS revised_7d
            FROM {relation} AS b
            WHERE b.ingested_at > %s - interval '7 days'
              AND EXISTS (SELECT 1 FROM {relation} AS o WHERE {matches} AND o.id < b.id)
            """
        ).format(columns=columns, relation=relation, matches=matches),
        (now,),
    )
    label, about = SOURCE_LABELS[name]
    warn_after, error_after = FRESHNESS_HOURS[name]
    return {
        'name': name,
        'label': label,
        'about': about,
        **_clean(summary),
        **cur.fetchone(),
        'freshness': freshness(name, summary['last_new_rows_at'], now),
        'warn_after_hours': warn_after,
        'error_after_hours': error_after,
    }


def _dbt(cur, now: datetime) -> dict | None:
    """The newest dbt invocation: test counts, and which models could not be built.

    Test counts (passed, warned, failed, errored, skipped, not_passing) and the pass
    rate cover tests and unit tests only. Models, seeds and snapshots are counted
    separately, so a model that did not build cannot hide inside a test count.
    """
    cur.execute(
        """
        WITH latest AS (
            SELECT invocation_id, ran_at FROM ops.dbt_test_results
            ORDER BY ran_at DESC LIMIT 1
        ),
        tests AS (
            SELECT r.* FROM ops.dbt_test_results AS r JOIN latest USING (invocation_id)
            WHERE r.resource_type IN ('test', 'unit_test')
        ),
        models AS (
            SELECT r.* FROM ops.dbt_test_results AS r JOIN latest USING (invocation_id)
            WHERE r.resource_type IN ('model', 'seed', 'snapshot')
        )
        SELECT
            (SELECT ran_at FROM latest) AS ran_at,
            (SELECT count(*) FROM tests WHERE status = 'pass') AS passed,
            (SELECT count(*) FROM tests WHERE status = 'warn') AS warned,
            (SELECT count(*) FROM tests WHERE status = 'fail') AS failed,
            (SELECT count(*) FROM tests WHERE status IN ('error', 'runtime error')) AS errored,
            (SELECT count(*) FROM tests WHERE status = 'skipped') AS skipped,
            (SELECT coalesce(array_agg(unique_id ORDER BY unique_id), '{}') FROM tests
              WHERE status NOT IN ('pass', 'skipped')) AS not_passing,
            (SELECT count(*) FROM models
              WHERE status IN ('error', 'runtime error')) AS models_errored,
            (SELECT coalesce(array_agg(unique_id ORDER BY unique_id), '{}') FROM models
              WHERE status IN ('error', 'runtime error')) AS models_failed,
            (SELECT count(*) FROM models WHERE status = 'skipped') AS models_skipped
        """
    )
    latest = cur.fetchone()
    if not latest or latest['ran_at'] is None:
        return None
    cur.execute(
        """
        SELECT round(100.0 * count(*) FILTER (WHERE status = 'pass')
                     / nullif(count(*) FILTER (WHERE status <> 'skipped'), 0), 1)
               AS pass_rate_7d
        FROM ops.dbt_test_results
        WHERE ran_at > %s - interval '7 days'
          AND resource_type IN ('test', 'unit_test')
        """,
        (now,),
    )
    result = _clean({**latest, **cur.fetchone()})
    # Show names without the project prefix.
    result['not_passing'] = [name.split('.', 2)[-1] for name in latest['not_passing']]
    result['models_failed'] = [name.split('.', 2)[-1] for name in latest['models_failed']]
    return result


def _database(cur) -> dict:
    """The database size and the 5 largest tables (with their indexes), for the owner.

    The disk is 32 GB and does not grow by itself, so a slow rise should be seen early.
    """
    cur.execute('SELECT pg_database_size(current_database()) AS size_bytes')
    size = cur.fetchone()['size_bytes']
    cur.execute(
        """
        SELECT n.nspname || '.' || c.relname AS name,
               pg_total_relation_size(c.oid) AS size_bytes
        FROM pg_class AS c JOIN pg_namespace AS n ON n.oid = c.relnamespace
        WHERE c.relkind IN ('r', 'm', 'p')
          AND n.nspname NOT IN ('pg_catalog', 'information_schema')
          AND n.nspname NOT LIKE 'pg\\_%'
        ORDER BY size_bytes DESC, name
        LIMIT 5
        """
    )
    return {'size_bytes': size, 'largest_tables': cur.fetchall()}


def _human_size(size: int) -> str:
    if size < 1024:
        return f'{size} B'
    value = float(size)
    for unit in ('kB', 'MB', 'GB', 'TB'):
        value /= 1024
        if value < 1024 or unit == 'TB':
            return f'{value:.1f} {unit}'
    raise AssertionError('unreachable')


def format_database(database: dict) -> str:
    """One line for the CI log, for example: database 1.2 GB; largest: bronze.x 812.4 MB, ..."""
    tables = ', '.join(
        f'{t["name"]} {_human_size(t["size_bytes"])}' for t in database['largest_tables']
    )
    return f'database {_human_size(database["size_bytes"])}; largest: {tables}'


def _quarantine(cur, now: datetime) -> dict:
    """Distinct bad records seen in the last 24 hours (a repeat counts once)."""
    cur.execute(
        """
        SELECT reason, count(*) AS records
        FROM ops.quarantine
        WHERE last_seen_at > %s - interval '24 hours'
        GROUP BY reason
        ORDER BY records DESC, reason
        """,
        (now,),
    )
    reasons = cur.fetchall()
    return {'records_24h': sum(r['records'] for r in reasons), 'reasons_24h': reasons}


def _today(conn: psycopg.Connection, now: datetime) -> dict:
    """Today's settlement periods (UK local day), as far as they have loaded."""
    day = now.astimezone(LONDON).date()
    result = {'settlement_date': day.isoformat(), 'expected_periods': periods_in_day(day),
              'periods': []}
    try:
        with conn.cursor(row_factory=dict_row) as cur:
            cur.execute(
                """
                SELECT g.settlement_period AS period, g.start_time, g.demand_mw,
                       g.total_generation_mw, g.wind_mw, g.wind_share_pct,
                       c.forecast_gco2_kwh AS gb_carbon_gco2_kwh
                FROM gold.gold_generation_halfhourly AS g
                LEFT JOIN silver.silver_carbon_regional AS c
                    ON c.region_id = 18 AND c.period_start = g.start_time
                WHERE g.settlement_date = %s
                ORDER BY g.settlement_period
                """,
                (day,),
            )
            result['periods'] = [_clean(row) for row in cur.fetchall()]
    except psycopg.errors.UndefinedTable:
        pass  # dbt has not built gold yet
    return result


def _right_now(conn: psycopg.Connection) -> dict | None:
    """The newest complete half hour, from the gold and silver tables (if built)."""
    try:
        with conn.cursor(row_factory=dict_row) as cur:
            cur.execute(
                """
                SELECT g.start_time AS period_start, g.demand_mw, g.wind_share_pct,
                       g.renewable_share_pct, g.total_generation_mw,
                       c.forecast_gco2_kwh AS gb_carbon_gco2_kwh
                FROM gold.gold_generation_halfhourly AS g
                LEFT JOIN silver.silver_carbon_regional AS c
                    ON c.region_id = 18 AND c.period_start = g.start_time
                WHERE g.demand_mw IS NOT NULL
                ORDER BY g.start_time DESC
                LIMIT 1
                """
            )
            return _clean(cur.fetchone())
    except psycopg.errors.UndefinedTable:
        return None  # dbt has not built gold yet


def _plural(count: int, noun: str) -> str:
    return f'{count} {noun}' if count == 1 else f'{count} {noun}s'


def _problem_line(problem: dict) -> str:
    part = problem['part']
    if part == 'forced':
        return 'This failure was made on purpose, to test the alert.'
    label = 'The run' if part == 'run' else SOURCE_LABELS[part][0]
    return f'{label}: {SENTENCES[problem["category"]]}.'


# What `status['dashboard_export']['category']` may say (gridpipe.export.CATEGORIES).
EXPORT_CATEGORIES = ('database', 'timeout', 'io', 'other')


def verdict(status: dict) -> dict:
    """The headline of the page: {'state': 'ok'|'warn'|'fail', 'heading', 'details'}.

    The first rule that matches wins. (The page adds one more rule on top: if the
    page itself is older than 2 hours, it says so. That needs the reader's clock.)
    One more rule comes last, because it never hides a worse state: if the dashboard
    data was not updated (`status['dashboard_export']`), that is added as a detail,
    and a state that was `ok` becomes `warn`.
    """
    result = _verdict(status)
    export = status.get('dashboard_export')
    if export and not export.get('ok', True):
        category = export.get('category')
        if category not in EXPORT_CATEGORIES:
            category = 'other'  # only a fixed word is ever published
        result['details'].append(f'Dashboard data was not updated ({category}).')
        if result['state'] == 'ok':
            result['state'] = 'warn'
            result['heading'] = 'Running, but the dashboard data was not updated.'
    return result


def _late_line(source: dict) -> str:
    """One line for a late source. A warn-only source says why it never turns red."""
    if source['error_after_hours'] is None:
        missing = (
            'no rows loaded yet.' if source['last_new_rows_at'] is None
            else f'no new rows for more than {source["warn_after_hours"]} hours.'
        )
        return f'{source["label"]}: {missing} {WARN_ONLY_NOTE}'
    return (
        f'{source["label"]}: no new rows for more than {source["warn_after_hours"]} hours '
        f'(an alert after {source["error_after_hours"]}).'
    )


def _verdict(status: dict) -> dict:
    run = status['last_run']
    dbt = status['dbt']
    sources = status['sources']

    def result(state: str, heading: str, *details: str) -> dict:
        return {'state': state, 'heading': heading, 'details': list(details)}

    if not run:
        return result('warn', 'No runs recorded yet.')
    if run['status'] == 'running':
        return result(
            'fail', 'The last run has not finished.',
            'It may have been cancelled or lost its connection. '
            'The next hourly run starts fresh.',
        )
    if run['status'] == 'failed':
        return result('fail', 'The last run failed.', *map(_problem_line, run['problems']))
    stale = [s for s in sources if s['freshness'] == 'stale']
    if stale:
        return result('fail', 'Some data has stopped arriving.', *(
            f'{s["label"]}: no rows loaded yet.' if s['last_new_rows_at'] is None
            else f'{s["label"]}: no new rows for more than {s["error_after_hours"]} hours.'
            for s in stale
        ))
    if dbt and dbt['models_errored']:
        return result(
            'fail', f'Data loaded, but {_plural(dbt["models_errored"], "model")} '
            'could not be built.',
            f'Not built: {", ".join(dbt["models_failed"])}. '
            'Tests that depend on them did not run.',
        )
    if dbt and dbt['failed'] + dbt['errored']:
        broken = dbt['failed'] + dbt['errored']
        return result('fail', f'Data loaded, but {_plural(broken, "data test")} failed.')
    if dbt is None or parse_utc(dbt['ran_at']) < parse_utc(run['started_at']):
        return result(
            'warn', 'Data loaded, but the data models were not rebuilt after the last run.',
            'No data test results are recorded yet.' if dbt is None
            else 'The data test results below are from an earlier run.',
        )
    late = [s for s in sources if s['freshness'] == 'late']
    if late:
        return result('warn', 'Running, but some data is late.', *map(_late_line, late))
    if dbt['warned']:
        return result('warn', f'Running, with {_plural(dbt["warned"], "data test warning")}.')
    return result('ok', 'Running normally. The data is up to date.')


def build_status(conn: psycopg.Connection, now: datetime | None = None) -> dict:
    now = now or datetime.now(UTC)
    with conn.cursor(row_factory=dict_row) as cur:
        last_run = _last_run(cur)
        recent = _recent_runs(cur)
        sources = [_source(cur, now, name, *details) for name, details in SOURCES.items()]
        dbt = _dbt(cur, now)
        quarantine = _quarantine(cur, now)
        database = _database(cur)
    status = {
        'generated_at': _json_value(now),
        'last_run': last_run,
        'recent_runs': recent,
        'sources': sources,
        'dbt': dbt,
        'quarantine': quarantine,
        'database': database,
        'right_now': _right_now(conn),
        'today': _today(conn, now),
        'repository': 'https://github.com/skeptre/gb-grid-pipeline',
        'attribution': attribution(now.year),
    }
    status['verdict'] = verdict(status)
    return status


def write_site(out_dir: Path, status: dict) -> None:
    out_dir = Path(out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    shutil.copytree(PAGE_DIR, out_dir, dirs_exist_ok=True)
    (out_dir / 'status.json').write_text(json.dumps(status, indent=1) + '\n', encoding='utf-8')
