"""Load one API response (one batch) into bronze, in one transaction.

Steps:
  1. record the batch in ops.ingest_batches
  2. COPY the parsed rows into a temporary table (fast bulk load)
  3. INSERT them into the bronze table, skipping versions already there
     (ON CONFLICT DO NOTHING on the (key, record_hash) unique constraint)
  4. put the rejected records in ops.quarantine with their reasons
  5. write the counts back on the batch row

If any step fails, the whole batch is rolled back.
"""
from __future__ import annotations

from dataclasses import dataclass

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
) -> BatchResult:
    schema, table = source.table.split('.')
    target = sql.Identifier(schema, table)
    columns = (*source.columns, 'record_hash')
    column_list = sql.SQL(', ').join(sql.Identifier(name) for name in columns)
    fetched = len(parsed.rows) + len(parsed.rejects)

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
                cur.execute(
                    sql.SQL(
                        'INSERT INTO {target} (batch_id, {columns}) '
                        'SELECT %s, {columns} FROM batch_rows ON CONFLICT DO NOTHING'
                    ).format(target=target, columns=column_list),
                    (batch_id,),
                )
                inserted = cur.rowcount

        if parsed.rejects:
            with conn.cursor() as cur:
                cur.executemany(
                    'INSERT INTO ops.quarantine (batch_id, source, reason, record) '
                    'VALUES (%s, %s, %s, %s)',
                    [(batch_id, source.name, r.reason, Jsonb(r.record)) for r in parsed.rejects],
                )

        conn.execute(
            'UPDATE ops.ingest_batches SET rows_inserted = %s, rows_quarantined = %s '
            'WHERE batch_id = %s',
            (inserted, len(parsed.rejects), batch_id),
        )

    return BatchResult(batch_id, fetched, inserted, len(parsed.rejects))
