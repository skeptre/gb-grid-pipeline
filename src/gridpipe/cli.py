"""Command line: `gridpipe <command>`.

    gridpipe migrate                      apply database migrations
    gridpipe run                          one normal (hourly) run
    gridpipe backfill --start D --end D   load whole past days
    gridpipe replay --source S PATH...    load saved raw responses again (files or folders)
    gridpipe wait-db                      wait until the database accepts connections
    gridpipe record-dbt-results FILE      keep dbt test and model results (run_results.json)
    gridpipe status --out DIR             write the status page (status.json + index.html)
                                          and the dashboard data (DIR/data/*.json)
    gridpipe setup-pipeline-login         the pipeline's own database login (run as the admin)
    gridpipe set-github-login --to pipeline|admin   put that login into GitHub (run by the owner)

Database settings come from PGHOST, PGUSER, PGPASSWORD, PGDATABASE, ... or
from a file given with --env-file (for example .env.azure).
"""
from __future__ import annotations

import argparse
import logging
import os
import signal
import sys
from datetime import UTC, date, datetime
from pathlib import Path

from gridpipe import db
from gridpipe.config import (
    env_conflicts,
    load_env_file,
    load_settings,
    parse_sources,
    read_env_file,
)
from gridpipe.timeutil import parse_utc


def _print_result(result) -> None:
    for source in result.sources:
        line = (
            f'{source.name:<16} windows={source.windows:<3} fetched={source.fetched:<6} '
            f'new={source.inserted:<6} quarantined={source.quarantined}'
        )
        if source.gap:
            line += '  GAP: older data needs a backfill'
        if source.error:
            line += f'  FAILED: {source.error}'
        print(line)
    print(
        f'run {result.run_id}: {result.status.upper()} '
        f'(fetched {result.rows_fetched}, new {result.rows_inserted}, '
        f'quarantined {result.rows_quarantined})'
    )


def install_signal_handlers() -> None:
    """Turn SIGTERM into KeyboardInterrupt, the same as Ctrl-C.

    A cancelled CI job sends SIGTERM. As a KeyboardInterrupt it unwinds the
    run, so the run's row ends as `failed` ("interrupted") and not `running`.
    """

    def stop(signum, frame):
        raise KeyboardInterrupt('SIGTERM')

    signal.signal(signal.SIGTERM, stop)


def configure_logging(verbose: bool) -> None:
    logging.basicConfig(
        level=logging.DEBUG if verbose else logging.INFO,
        format='%(asctime)s %(levelname)s %(name)s: %(message)s',
    )
    # The Azure SDK logs every request URL at INFO. That would put the storage
    # account name in the public CI log, also with -v.
    logging.getLogger('azure').setLevel(logging.WARNING)


def _write_status(conn, out: Path) -> int:
    """The status page, and the dashboard data next to it. Always exit 0 when the page is written.

    The export can fail without hurting the page. A failure is logged (with its traceback),
    its category goes into status.json and meta.json, and the headline says
    "Dashboard data was not updated (<category>)", so it cannot go unseen.
    """
    from gridpipe import export, status  # here, so `gridpipe --help` works without a database

    page = status.build_status(conn)
    now = datetime.now(UTC)
    data_dir = out / 'data'
    failed = None
    try:
        files = export.build_export(conn, now)
        export.write_files(data_dir, files)
    except Exception as exc:  # not BaseException: Ctrl-C and SIGTERM still stop the job
        failed = export.category(exc)
        logging.getLogger(__name__).exception('dashboard export failed (%s)', failed)
        print(f'::warning::Dashboard data was not updated ({failed}). '
              'The status page was still written.')
        page['dashboard_export'] = {'ok': False, 'category': failed}
        page['verdict'] = status.verdict(page)
        export.remove_files(data_dir)
    status.write_site(out, page)
    if failed:
        try:
            export.write_files(data_dir, export.error_files(failed, now))
        except Exception:
            logging.getLogger(__name__).exception('could not write the export error file')
    else:
        print(f'dashboard data written ({len(files)} files)')
    run = page['last_run'] or {}
    print(f"status page written to {out} (last run: {run.get('status', 'none')})")
    print(status.format_database(page['database']))
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog='gridpipe', description='GB grid data pipeline')
    parser.add_argument('--env-file', type=Path, help='read KEY=VALUE settings from this file')
    parser.add_argument('-v', '--verbose', action='store_true', help='show debug logging')
    commands = parser.add_subparsers(dest='command', required=True)

    commands.add_parser('migrate', help='apply database migrations')

    run = commands.add_parser('run', help='one normal run over every source')
    run.add_argument('--now', type=parse_utc, help='pretend the time is this (UTC ISO)')
    run.add_argument('--sources', type=parse_sources, help='comma-separated subset')
    run.add_argument('--trigger', choices=('schedule', 'manual'), default='schedule')
    run.add_argument(
        '--fail-on-purpose', action='store_true',
        help='record this run as failed and exit 1, to test the alerting',
    )

    backfill = commands.add_parser('backfill', help='load whole past days')
    backfill.add_argument('--start', type=date.fromisoformat, required=True)
    backfill.add_argument('--end', type=date.fromisoformat, required=True)
    backfill.add_argument('--sources', type=parse_sources)

    replay = commands.add_parser('replay', help='load saved raw responses again')
    replay.add_argument('--source', required=True, choices=sorted(parse_sources('all')))
    replay.add_argument(
        '--fetched-at',
        type=parse_utc,
        help='fetch time of ONE file whose path does not show it, e.g. 2026-12-09T01:17:05Z',
    )
    replay.add_argument(
        'paths', nargs='+', type=Path, help='raw files (.json, .json.gz) or folders of them'
    )

    wait = commands.add_parser('wait-db', help='wait until the database accepts connections')
    wait.add_argument('--timeout', type=float, default=300)
    wait.add_argument('--interval', type=float, default=10)

    results = commands.add_parser(
        'record-dbt-results', help='keep dbt test and model results'
    )
    results.add_argument('file', type=Path, help='dbt target/run_results.json')
    results.add_argument('--run-id', type=int, help='pipeline run to link to (default: latest)')

    status = commands.add_parser('status', help='write the status page files')
    status.add_argument('--out', type=Path, required=True, help='folder for the page')

    setup = commands.add_parser(
        'setup-pipeline-login',
        help="create or repair the pipeline's own database login (run with the admin's file)",
    )
    setup.add_argument('--login', default='gridpipe', help='name of the login (default: gridpipe)')
    setup.add_argument(
        '--out', type=Path, default=None,
        help='where the new settings file goes (default: .env.pipeline beside the --env-file)',
    )
    setup.add_argument('--repo', default='skeptre/gb-grid-pipeline', help='GitHub repository')
    modes = setup.add_mutually_exclusive_group()
    modes.add_argument('--rehearse', action='store_true',
                       help='do everything, test it as the login, then roll back')
    modes.add_argument('--check', action='store_true',
                       help='read only: the facts and any object the login does not own')
    modes.add_argument('--rotate', action='store_true', help='a new password, then repair')
    modes.add_argument('--undo', action='store_true',
                       help='hand everything back to the admin and drop the login')
    setup.add_argument('--force', action='store_true',
                       help='with --undo: go on when GitHub cannot be asked')

    github = commands.add_parser(
        'set-github-login',
        help="set GitHub's PGUSER and PGPASSWORD from the --env-file (the owner runs this)",
    )
    github.add_argument('--to', choices=('pipeline', 'admin'), required=True,
                        help='which login the file holds: the pipeline login or the admin')
    github.add_argument('--repo', default='skeptre/gb-grid-pipeline', help='GitHub repository')
    return parser


def main(argv: list[str] | None = None) -> int:
    install_signal_handlers()
    args = build_parser().parse_args(argv)
    configure_logging(args.verbose)
    if args.env_file:
        conflicts = env_conflicts(read_env_file(args.env_file), os.environ)
        if conflicts:
            print(
                'error: your shell already has ' + ' and '.join(conflicts) + '. An env file '
                'never overrides the shell. Open a new window and run the command again.',
                file=sys.stderr,
            )
            return 2
        load_env_file(args.env_file)

    if args.command == 'set-github-login':
        from gridpipe import githublogin

        if not args.env_file:
            print('error: set-github-login needs --env-file (the file with the login).',
                  file=sys.stderr)
            return 2
        return githublogin.set_github_login(args.env_file, to=args.to, repo=args.repo)

    if args.command == 'wait-db':
        return 0 if db.wait_for_db(args.timeout, args.interval) else 1

    if args.command == 'setup-pipeline-login':
        from gridpipe import dblogin

        chosen = [m for m in ('rehearse', 'check', 'rotate', 'undo') if getattr(args, m)]
        mode = chosen[0] if chosen else 'switch'
        # beside the admin's file, so the two never end up in different folders (L4)
        out = args.out or (args.env_file.parent if args.env_file else Path()) / '.env.pipeline'
        with db.connect() as conn:
            return dblogin.run_setup(
                conn, mode=mode, login=args.login, env_file=args.env_file, out=out,
                repo=args.repo, force=args.force,
            )

    settings = load_settings()
    try:
        return _run_database_command(args, settings)
    except db.LoginGuardError as exc:
        print(f'error: {exc}', file=sys.stderr)
        return 2


def _run_database_command(args, settings) -> int:
    # Imported here so `gridpipe --help` works without a database.
    from gridpipe import dbt_results, ingest

    with db.connect() as conn:
        db.check_pipeline_login(conn)  # before the switch this does nothing
        if args.command == 'migrate':
            applied = db.apply_migrations(conn)
            print(f'applied: {applied}' if applied else 'schema is up to date')
            return 0
        if args.command == 'record-dbt-results':
            stored = dbt_results.record_dbt_results(conn, args.file, args.run_id)
            print(f'stored {stored} results')
            return 0
        if args.command == 'status':
            return _write_status(conn, args.out)
        if args.command == 'run':
            result = ingest.run(
                settings,
                now=args.now,
                trigger=args.trigger,
                sources=args.sources,
                conn=conn,
                fail_on_purpose=args.fail_on_purpose,
            )
        elif args.command == 'backfill':
            result = ingest.backfill(
                settings, args.start, args.end, sources=args.sources, conn=conn
            )
        else:  # replay
            try:
                result = ingest.replay(
                    settings, args.source, args.paths, conn=conn, fetched_at=args.fetched_at
                )
            except ValueError as exc:  # refused before any run was recorded
                print(f'error: {exc}', file=sys.stderr)
                return 2
    _print_result(result)
    return 0 if result.status == 'success' else 1


if __name__ == '__main__':
    sys.exit(main())
