"""Keep the result of every dbt test and model, so history survives each run.

dbt writes target/run_results.json after `dbt build`. This reads the test,
unit-test, model, seed and snapshot entries from it and stores them in
ops.dbt_test_results, linked to the pipeline run. A model that failed to
build (and the tests skipped because of it) must show on the status page,
so models are kept too. The status counts keep tests and models apart with
the resource_type column.
"""
from __future__ import annotations

import json
from pathlib import Path

import psycopg

from gridpipe.timeutil import parse_utc

TEST_TYPES = ('test', 'unit_test')
MODEL_TYPES = ('model', 'seed', 'snapshot')
STORED_TYPES = (*TEST_TYPES, *MODEL_TYPES)


def latest_run_id(conn: psycopg.Connection) -> int | None:
    row = conn.execute(
        'SELECT run_id FROM ops.pipeline_runs ORDER BY started_at DESC, run_id DESC LIMIT 1'
    ).fetchone()
    return row[0] if row else None


def record_dbt_results(conn: psycopg.Connection, path: Path, run_id: int | None = None) -> int:
    """Store the tests and models in a run_results.json. Returns how many new rows were stored.

    Loading the same file twice stores nothing new (unique per dbt invocation).
    """
    document = json.loads(Path(path).read_text(encoding='utf-8'))
    metadata = document.get('metadata', {})
    invocation_id = metadata['invocation_id']
    ran_at = parse_utc(metadata['generated_at'])
    run_id = run_id if run_id is not None else latest_run_id(conn)

    rows = []
    for result in document.get('results', []):
        resource_type = result['unique_id'].split('.', 1)[0]
        if resource_type not in STORED_TYPES:
            continue
        seconds = result.get('execution_time')
        rows.append(
            (
                run_id,
                invocation_id,
                result['unique_id'],
                resource_type,
                result['status'],
                result.get('failures'),
                (result.get('message') or None),
                round(seconds, 3) if seconds is not None else None,
                ran_at,
            )
        )
    if not rows:
        return 0
    with conn.transaction(), conn.cursor() as cur:
        cur.executemany(
            """
            INSERT INTO ops.dbt_test_results
                (run_id, invocation_id, unique_id, resource_type, status, failures,
                 message, execution_seconds, ran_at)
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)
            ON CONFLICT (invocation_id, unique_id) DO NOTHING
            """,
            rows,
        )
        return max(cur.rowcount, 0)
