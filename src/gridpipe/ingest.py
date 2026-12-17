"""The ingest flow: decide what to fetch, fetch it, keep it, load it.

For each source, one run does this:

    watermark (how far we got) - look-back  ->  now (+ forecast horizon)
          cut into chunks -> for each chunk, closest to now first:
              fetch -> save raw bytes -> parse -> load bronze
          all chunks loaded -> move the watermark to the newest data loaded
          (forecasts: to now)

A chunk that fails does not stop the others: the newest data still loads.
Two failed chunks in a row stop the source, so an API outage ends quickly.
If any chunk fails, that source's watermark stays where it was, so the next
run asks for the same data again. Other sources still load. The run is then
marked failed, which makes the GitHub job fail and raises the alert.
"""
from __future__ import annotations

import gzip
import hashlib
import json
import logging
import os
from collections.abc import Iterator, Sequence
from contextlib import contextmanager, suppress
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from pathlib import Path

import httpx
import psycopg

from gridpipe.config import Settings
from gridpipe.errors import categorise
from gridpipe.http import fetch, make_client
from gridpipe.load import load_batch
from gridpipe.sources import SOURCES, Source
from gridpipe.storage import (
    RawStore,
    fetched_at_from_key,
    make_store,
    raw_key,
    source_folder_from_key,
)
from gridpipe.timeutil import UTC, Window, london_midnight_utc, split_window

logger = logging.getLogger(__name__)

# No watermark yet: start this far back. 9 days covers what the dbt data
# checks look at (complete half hours for the last 8 days, no missing day in
# the last 7), so a brand-new deployment passes its first run without a backfill.
FIRST_RUN_LOOKBACK = timedelta(days=9)
MAX_CATCH_UP = timedelta(days=14)  # never reach further back than this in a normal run
GAP_MESSAGE = (
    'no new data for 14 days: the feed may be down or the pipeline did not run; '
    'if data is missing, run gridpipe backfill'
)
FUTURE_TOLERANCE = timedelta(minutes=5)  # a record later than now + this is ignored for progress
MAX_FAILURES_IN_A_ROW = 2  # then the source stops and the windows not tried are skipped


@dataclass
class SourceResult:
    name: str
    windows: int = 0
    fetched: int = 0
    inserted: int = 0
    quarantined: int = 0
    gap: bool = False
    error: str | None = None
    category: str | None = None  # gridpipe.errors category of the error
    newest: datetime | None = None  # newest progress_column value loaded


@dataclass
class RunResult:
    run_id: int
    status: str
    rows_fetched: int = 0
    rows_inserted: int = 0
    rows_quarantined: int = 0
    errors: dict[str, str] = field(default_factory=dict)
    categories: dict[str, str] = field(default_factory=dict)  # same keys as errors
    sources: list[SourceResult] = field(default_factory=list)


class ForcedFailure(Exception):
    """Raised on purpose by `gridpipe run --fail-on-purpose`, to test alerts."""


# ------------------------------------------------------------------ planning


def plan_windows(
    source: Source, high_water: datetime | None, now: datetime
) -> tuple[list[Window], bool]:
    """The windows to fetch this run, and whether the watermark is older than the cap (a gap)."""
    start = high_water - source.lookback if high_water else now - FIRST_RUN_LOOKBACK
    floor = now - MAX_CATCH_UP
    # Only data older than the cap is lost. A look-back that reaches past it
    # is just cut: everything since the watermark is still fetched.
    gap = high_water is not None and high_water < floor
    start = max(start, floor)
    end = now + source.horizon
    return split_window(Window(start, end), source.max_chunk), gap


# ------------------------------------------------------------- bookkeeping


def _ci_details() -> tuple[str | None, str | None]:
    sha = os.environ.get('GITHUB_SHA')
    server = os.environ.get('GITHUB_SERVER_URL')
    repo = os.environ.get('GITHUB_REPOSITORY')
    run_id = os.environ.get('GITHUB_RUN_ID')
    url = f'{server}/{repo}/actions/runs/{run_id}' if server and repo and run_id else None
    return sha, url


def start_run(conn: psycopg.Connection, trigger: str) -> int:
    sha, url = _ci_details()
    return conn.execute(
        'INSERT INTO ops.pipeline_runs (trigger, git_sha, ci_run_url) '
        'VALUES (%s, %s, %s) RETURNING run_id',
        (trigger, sha, url),
    ).fetchone()[0]


def finish_run(conn: psycopg.Connection, result: RunResult) -> None:
    # `<part> [<category>]: <text>`. The page publishes only the part and the category.
    message = '; '.join(
        f'{name} [{result.categories.get(name, "other")}]: {error}'
        for name, error in result.errors.items()
    ) or None
    conn.execute(
        """
        UPDATE ops.pipeline_runs
        SET finished_at = now(), status = %s, rows_fetched = %s, rows_inserted = %s,
            rows_quarantined = %s, error_message = %s
        WHERE run_id = %s
        """,
        (
            result.status,
            result.rows_fetched,
            result.rows_inserted,
            result.rows_quarantined,
            message,
            result.run_id,
        ),
    )


def get_watermark(conn: psycopg.Connection, source: str) -> datetime | None:
    row = conn.execute(
        'SELECT high_water FROM ops.watermarks WHERE source = %s', (source,)
    ).fetchone()
    return row[0] if row else None


def set_watermark(conn: psycopg.Connection, source: str, high_water: datetime) -> None:
    conn.execute(
        """
        INSERT INTO ops.watermarks (source, high_water) VALUES (%s, %s)
        ON CONFLICT (source) DO UPDATE
        SET high_water = GREATEST(ops.watermarks.high_water, EXCLUDED.high_water),
            updated_at = now()
        """,
        (source, high_water),
    )


def _short_error(exc: Exception) -> str:
    return f'{type(exc).__name__}: {exc}'[:500]


# ------------------------------------------------------------------ fetching


def _base_url(settings: Settings, source: Source) -> str:
    return settings.elexon_base_url if source.api == 'elexon' else settings.carbon_base_url


def closest_to_now_first(windows: Sequence[Window], now: datetime) -> list[Window]:
    """The window that contains `now` first, then the others by distance from now.

    For a source that only looks back this is newest first. For a forecast
    (carbon asks for 4 days ahead) the far future comes last, so a failing
    far-future window cannot stop the source before today's window is asked for.
    """

    def key(window: Window):
        if window.start <= now <= window.end:
            distance = timedelta(0)
        else:
            distance = min(abs(window.start - now), abs(window.end - now))
        return (distance, -window.start.timestamp())

    return sorted(windows, key=key)


def ingest_windows(
    conn: psycopg.Connection,
    client: httpx.Client,
    store: RawStore,
    settings: Settings,
    source: Source,
    run_id: int,
    windows: Sequence[Window],
    now: datetime | None = None,
) -> SourceResult:
    """Load the windows closest to now first. Never raises an Exception.

    A failed window is recorded in `result.error` and the next one is tried.
    After MAX_FAILURES_IN_A_ROW failures in a row the rest are skipped.
    """
    result = SourceResult(source.name)
    failures: list[str] = []
    categories: list[str] = []
    in_a_row = 0
    skipped = 0
    now = now or datetime.now(UTC)
    ordered = closest_to_now_first(windows, now)
    for position, window in enumerate(ordered):
        stage = None  # a bug in our own code stays 'other'; only typed errors name a cause
        try:
            path, params = source.request(window)
            response = fetch(client, _base_url(settings, source) + path, params)
            # Keep the exact bytes before touching the database.
            fetched_at = datetime.now(UTC).replace(microsecond=0)
            key = raw_key(source.name, fetched_at, window)
            stage = 'storage'
            store.put_bytes(key, gzip.compress(response.body))
            stage = 'bad_response'
            parsed = source.parse(response.json())
            stage = None
            batch = load_batch(
                conn,
                source,
                run_id,
                window,
                key,
                hashlib.sha256(response.body).hexdigest(),
                response.status,
                parsed,
                fetched_at=fetched_at,
            )
        except Exception as exc:  # noqa: BLE001 - a bad window must not block the newer data
            logger.exception('%s: window %s failed', source.name, window)
            failures.append(_short_error(exc))
            categories.append(categorise(exc, stage))
            in_a_row += 1
            if in_a_row == MAX_FAILURES_IN_A_ROW:
                skipped = len(ordered) - position - 1
                break
            continue
        in_a_row = 0
        if source.progress_column:
            times = [
                row[source.progress_column]
                for row in parsed.rows
                if row[source.progress_column] is not None
                and row[source.progress_column] <= now + FUTURE_TOLERANCE
            ]
            if times:
                result.newest = max(result.newest or max(times), max(times))
        result.windows += 1
        result.fetched += batch.fetched
        result.inserted += batch.inserted
        result.quarantined += batch.quarantined
    if failures:
        result.category = categories[0]
        if len(failures) == 1:
            result.error = failures[0]
        else:
            counts = f'{len(failures)} of {len(windows)} windows failed'
            if skipped:
                counts += f', {skipped} skipped after {MAX_FAILURES_IN_A_ROW} failures in a row'
            result.error = f'{counts}; first: {failures[0]}'
    return result


@contextmanager
def _recorded_run(conn: psycopg.Connection, trigger: str) -> Iterator[RunResult]:
    """Record a run, and always end it with a final status.

    Normal end: `success`, or `failed` when there are errors. Any exception,
    also a cancel (KeyboardInterrupt, which `gridpipe` also raises on SIGTERM):
    `failed`, with the reason in the run's errors. The exception is raised again.
    """
    result = RunResult(run_id=start_run(conn, trigger), status='running')
    try:
        yield result
    except BaseException as exc:
        result.status = 'failed'
        if isinstance(exc, Exception):
            result.errors['run'] = _short_error(exc)
        else:
            result.errors['run'] = f'interrupted: {type(exc).__name__}'
        result.categories['run'] = categorise(exc)

        with suppress(Exception):
            finish_run(conn, result)
        raise
    result.status = 'failed' if result.errors else 'success'
    finish_run(conn, result)


def _add(run: RunResult, source_result: SourceResult) -> None:
    run.sources.append(source_result)
    run.rows_fetched += source_result.fetched
    run.rows_inserted += source_result.inserted
    run.rows_quarantined += source_result.quarantined
    if source_result.error:
        run.errors[source_result.name] = source_result.error
        run.categories[source_result.name] = source_result.category or 'other'


# ------------------------------------------------------------- entry points


def run(
    settings: Settings,
    *,
    now: datetime | None = None,
    trigger: str = 'schedule',
    sources: Sequence[str] | None = None,
    client: httpx.Client | None = None,
    store: RawStore | None = None,
    conn: psycopg.Connection | None = None,
    fail_on_purpose: bool = False,
) -> RunResult:
    """One normal (hourly) run over every chosen source."""
    now = (now or datetime.now(UTC)).astimezone(UTC).replace(microsecond=0)
    names = list(sources or settings.sources)
    client = client or make_client()
    store = store or make_store(settings)
    conn = conn or psycopg.connect(autocommit=True)

    with _recorded_run(conn, trigger) as result:
        for name in names:
            source = SOURCES[name]
            high_water = get_watermark(conn, name)
            windows, gap = plan_windows(source, high_water, now)
            if gap:
                logger.warning('%s: last loaded %s. %s', name, high_water, GAP_MESSAGE)
            try:
                source_result = ingest_windows(
                    conn, client, store, settings, source, result.run_id, windows, now
                )
            except Exception as exc:  # noqa: BLE001 - one broken source must not stop the others
                logger.exception('%s failed', name)
                source_result = SourceResult(
                    name, error=_short_error(exc), category=categorise(exc)
                )
            else:
                if source_result.error is None:
                    # The watermark follows the data actually loaded, never past now.
                    # Forecasts have no progress column: they keep the run time.
                    if source.progress_column is None:
                        progress = now
                    else:
                        progress = min(source_result.newest, now) if source_result.newest else None
                    if progress is not None:
                        set_watermark(conn, name, progress)
                    if gap:
                        # Only when nothing else went wrong: a real error is reported first.
                        source_result.error = GAP_MESSAGE
                        source_result.category = 'gap'
            source_result.gap = gap
            _add(result, source_result)

        if fail_on_purpose:
            result.errors['forced'] = 'forced failure (test of the alerting)'
            result.categories['forced'] = 'other'
    return result


def backfill(
    settings: Settings,
    start: date,
    end: date,
    *,
    sources: Sequence[str] | None = None,
    client: httpx.Client | None = None,
    store: RawStore | None = None,
    conn: psycopg.Connection | None = None,
) -> RunResult:
    """Load whole UK local days start..end (inclusive). Watermarks are not moved."""
    if start > end:
        raise ValueError('backfill start is after end')
    names = list(sources or settings.sources)
    client = client or make_client()
    store = store or make_store(settings)
    conn = conn or psycopg.connect(autocommit=True)

    whole_days = Window(london_midnight_utc(start), london_midnight_utc(end + timedelta(days=1)))
    with _recorded_run(conn, 'backfill') as result:
        for name in names:
            source = SOURCES[name]
            windows = split_window(whole_days, source.max_chunk)
            try:
                source_result = ingest_windows(
                    conn, client, store, settings, source, result.run_id, windows
                )
            except Exception as exc:  # noqa: BLE001
                logger.exception('%s failed', name)
                source_result = SourceResult(
                    name, error=_short_error(exc), category=categorise(exc)
                )
            _add(result, source_result)
    return result


def _read_raw_file(path: Path) -> object:
    data = path.read_bytes()
    if path.suffix.lower() == '.gz':
        data = gzip.decompress(data)
    return json.loads(data)


REPLAY_FUTURE_LIMIT = timedelta(minutes=5)  # a fetch time later than now + this is refused


def _expand_replay_paths(paths: Sequence[Path]) -> list[Path]:
    """Files stay as they are. A folder becomes its .json and .json.gz files.

    Only regular files are loaded. Symbolic links are refused, and so is
    anything whose real path leaves the folder that was given.
    """
    files: list[Path] = []
    for given in map(Path, paths):
        if given.is_symlink():
            raise ValueError(f'{given} is a symbolic link. Give the real file or folder.')
        if given.is_dir():
            root = given.resolve()
            found = []
            for path in given.rglob('*'):
                if not path.name.lower().endswith(('.json', '.json.gz')):
                    continue
                if path.is_symlink():
                    raise ValueError(f'{path} is a symbolic link. Replay does not follow links.')
                if not path.is_file():
                    continue
                if not path.resolve().is_relative_to(root):
                    raise ValueError(f'{path} is outside the folder {given}. Not replayed.')
                found.append(path)
            if not found:
                raise ValueError(f'{given} has no .json or .json.gz files to replay')
            files.extend(found)
        else:
            if not given.exists():
                raise ValueError(f'{given} does not exist')
            if not given.is_file():
                raise ValueError(f'{given} is not a regular file')
            files.append(given)
    return files


def _replay_plan(
    files: Sequence[Path], fetched_at: datetime | None, source_name: str
) -> list[tuple[datetime, Path]]:
    """(fetch time, file) for every file, in loading order, or ValueError.

    Nothing is written yet. Loading order is the fetch time, then the path,
    across all the arguments.
    """
    now = datetime.now(UTC)
    if fetched_at is not None:
        if fetched_at.tzinfo is None:
            raise ValueError('--fetched-at needs a time zone, for example 2026-12-09T01:17:05Z')
        if len(files) != 1:
            raise ValueError(
                f'--fetched-at is for one file only, but {len(files)} files were given. '
                'Run the replay once per file, or keep the folders of the download '
                '(the path shows the fetch time).'
            )
        if fetched_at_from_key(str(files[0])) is not None:
            raise ValueError(
                f'{files[0]} already shows its fetch time in its path. Remove --fetched-at.'
            )
    plan = []
    for path in files:
        folder = source_folder_from_key(str(path))
        if folder is not None and folder.lower() in SOURCES and folder.lower() != source_name:
            raise ValueError(
                f'{path} is in the folder {folder!r}, but the replay is for {source_name!r}. '
                'Use --source with the folder\'s name.'
            )
        moment = fetched_at_from_key(str(path)) or fetched_at
        if moment is None:
            raise ValueError(
                f'{path} does not show when it was fetched. Replay it from a download '
                'that keeps the folders (.../yyyy/mm/dd/hhmmss_<start>_<end>.json.gz), '
                'or give the time for this one file with --fetched-at 2026-12-09T01:17:05Z.'
            )
        moment = moment.astimezone(UTC)
        if moment > now + REPLAY_FUTURE_LIMIT:
            raise ValueError(
                f'{path}: the fetch time {moment:%Y-%m-%dT%H:%M:%SZ} is in the future. '
                'Check the date in the path or in --fetched-at.'
            )
        plan.append((moment, path))
    return sorted(plan, key=lambda item: (item[0], str(item[1])))


def replay(
    settings: Settings,
    source_name: str,
    paths: Sequence[Path],
    *,
    conn: psycopg.Connection | None = None,
    fetched_at: datetime | None = None,
) -> RunResult:
    """Load saved raw responses (.json or .json.gz) again, without calling any API.

    `paths` are files or folders (a folder is searched for *.json and *.json.gz).
    Each file is stored at the fetch time its path shows, and files are loaded in
    fetch-time order. A file whose path does not show it needs `fetched_at`, and
    then only one file may be given. Symbolic links, missing files, a folder of
    another source, and fetch times more than 5 minutes ahead of now are refused.
    Any problem raises ValueError before a run is recorded.
    """
    source = SOURCES[source_name]
    plan = _replay_plan(_expand_replay_paths(paths), fetched_at, source_name)
    conn = conn or psycopg.connect(autocommit=True)
    result = RunResult(run_id=start_run(conn, 'replay'), status='running')
    source_result = SourceResult(source.name)
    try:
        for moment, path in plan:
            body = path.read_bytes()
            parsed = source.parse(_read_raw_file(path))
            batch = load_batch(
                conn, source, result.run_id, None, str(path),
                hashlib.sha256(body).hexdigest(), None, parsed, fetched_at=moment,
            )
            source_result.windows += 1
            source_result.fetched += batch.fetched
            source_result.inserted += batch.inserted
            source_result.quarantined += batch.quarantined
    except Exception as exc:  # noqa: BLE001
        logger.exception('replay of %s failed', source_name)
        source_result.error = _short_error(exc)
        source_result.category = categorise(exc)
    _add(result, source_result)
    result.status = 'failed' if result.errors else 'success'
    finish_run(conn, result)
    return result
