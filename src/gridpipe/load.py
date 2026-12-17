"""Load one API response (one batch) into bronze, in one transaction.

Steps:
  1. record the batch in ops.ingest_batches
  2. COPY the parsed rows into a temporary table (fast bulk load)
  3. INSERT a row when its values differ from the version of that key that
     was current at `fetched_at` (the newest one fetched at or before it).
     So the same value fetched again adds nothing, a value that changed adds
     a version, and a value that comes back (A, B, A) adds a version too.
     A response from the past is placed at its own fetch time.
     The unique constraint (key, fetched_at, record_hash) makes loading the
     same response twice safe.
  4. put the rejected records in ops.quarantine with their reasons. A record
     that is already there (same source, reason and content) is not stored
     again: its seen_count goes up by one and its last_seen_at is set
  5. write the counts back on the batch row

If any step fails, the whole batch is rolled back.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime

import psycopg
from psycopg import sql
from psycopg.types.json import Jsonb

from gridpipe.sources import Parsed, Source
from gridpipe.timeutil import Window


@dataclass(frozen=True)
class BatchResult:
    batch_id: int
    fetched: int
    inserted: int
    quarantined: int


def _db_value(value):
    if isinstance(value, dict | list):
        return Jsonb(value)
    return value


def load_batch(
    conn: psycopg.Connection,
    source: Source,
    run_id: int,
    window: Window | None,
    raw_key: str | None,
    raw_sha256: str | None,
    http_status: int | None,
    parsed: Parsed,
    *,
    fetched_at: datetime,
) -> BatchResult:
    schema, table = source.table.split('.')
    target = sql.Identifier(schema, table)
    columns = (*source.columns, 'record_hash')
    column_list = sql.SQL(', ').join(sql.Identifier(name) for name in columns)
    r_columns = sql.SQL(', ').join(sql.SQL('r.{}').format(sql.Identifier(n)) for n in columns)
    key_match = sql.SQL(' AND ').join(
        sql.SQL('b.{col} = r.{col}').format(col=sql.Identifier(n)) for n in source.key_columns
    )
    prev_values = sql.SQL(', ').join(
        sql.SQL('prev.{}').format(sql.Identifier(n)) for n in source.value_columns
    )
    new_values = sql.SQL(', ').join(
        sql.SQL('r.{}').format(sql.Identifier(n)) for n in source.value_columns
    )
    b_values = sql.SQL(', ').join(
        sql.SQL('b.{}').format(sql.Identifier(n)) for n in source.value_columns
    )
    fetched = len(parsed.rows) + len(parsed.rejects) + parsed.identical_copies

    with conn.transaction():
        batch_id = conn.execute(
            """
            INSERT INTO ops.ingest_batches
                (run_id, source, window_start, window_end, raw_key, raw_sha256,
                 http_status, rows_fetched)
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s)
            RETURNING batch_id
            """,
            (
                run_id,
                source.name,
                window.start if window else None,
                window.end if window else None,
                raw_key,
                raw_sha256,
                http_status,
                fetched,
            ),
        ).fetchone()[0]

        inserted = 0
        if parsed.rows:
            conn.execute(
                sql.SQL(
                    'CREATE TEMP TABLE batch_rows ON COMMIT DROP AS '
                    'SELECT {columns} FROM {target} WITH NO DATA'
                ).format(columns=column_list, target=target)
            )
            with conn.cursor() as cur:
                copy_sql = sql.SQL('COPY batch_rows ({columns}) FROM STDIN').format(
                    columns=column_list
                )
                with cur.copy(copy_sql) as copy:
                    for row in parsed.rows:
                        copy.write_row([_db_value(row[name]) for name in columns])
                # Values are compared as values, not as hashes: jsonb 8 equals 8.0,
                # and numeric(6,3) absorbs float noise, so those make no version.
                cur.execute(
                    sql.SQL(
                        'INSERT INTO {target} (batch_id, fetched_at, {columns}) '
                        'SELECT %s, %s, {r_columns} FROM batch_rows AS r '
                        'LEFT JOIN LATERAL ('
                        '  SELECT b.id, {b_values} FROM {target} AS b '
                        '  WHERE {key_match} AND b.fetched_at <= %s '
                        '  ORDER BY b.fetched_at DESC, b.id DESC LIMIT 1'
                        ') AS prev ON true '
                        'WHERE prev.id IS NULL '
                        'OR ROW({prev_values}) IS DISTINCT FROM ROW({new_values}) '
                        'ON CONFLICT DO NOTHING'
                    ).format(
                        target=target,
                        columns=column_list,
                        r_columns=r_columns,
                        b_values=b_values,
                        key_match=key_match,
                        prev_values=prev_values,
                        new_values=new_values,
                    ),
                    (batch_id, fetched_at, fetched_at),
                )
                inserted = cur.rowcount

        if parsed.rejects:
            with conn.cursor() as cur:
                cur.executemany(
                    'INSERT INTO ops.quarantine (batch_id, source, reason, record) '
                    'VALUES (%s, %s, %s, %s) '
                    'ON CONFLICT (source, reason, record_hash) DO UPDATE '
                    'SET last_seen_at = now(), seen_count = ops.quarantine.seen_count + 1',
                    [(batch_id, source.name, r.reason, Jsonb(r.record)) for r in parsed.rejects],
                )

        conn.execute(
            'UPDATE ops.ingest_batches SET rows_inserted = %s, rows_quarantined = %s '
            'WHERE batch_id = %s',
            (inserted, len(parsed.rejects), batch_id),
        )

    return BatchResult(batch_id, fetched, inserted, len(parsed.rejects))
