# 0007. Versions are ordered by fetch time, not by id

**Status:** accepted, 15 Dec 2026. Updates 0001 and 0003.

## Context

Bronze keeps every version of a figure, and silver shows the newest one.
"Newest" was decided by bronze `id`, which is the order rows were written.
That is wrong in two cases:

- **A replay of an old file.** The file is loaded now, so its rows get new
  ids, and silver shows an old value as if it were the latest.
- **A value that comes back.** The API says A, then B, then A again. The
  unique rule `(key, record_hash)` stores A once, so the third fetch adds
  nothing, and silver keeps showing B.

## Decision

- Every bronze row has `fetched_at`: the time the API answered. It is the
  time in the raw file name (`<source>/yyyy/mm/dd/hhmmss_...`), so a replay
  of a saved file gets its original time.
- The unique rule is `(key, fetched_at, record_hash)`.
- A row is stored when its values differ from the version that was current
  at that fetch time (the newest one fetched at or before it). Values are
  compared as values, not as hashes: `8` and `8.0` are equal in jsonb, and
  `numeric(6,3)` absorbs float noise, so those make no new version. The
  hash is kept, but it is no longer what decides.
- Silver keeps, for each key, the version with the newest `fetched_at`
  (the higher id if they are equal). On incremental runs it finds that with
  a lookup per new key, not by ranking the whole table. The highest silver
  `_bronze_id` is read when dbt compiles the model and written into the SQL
  as a number. A subquery in its place made PostgreSQL read the whole table
  once V004 had rewritten it. A test checks this with `EXPLAIN`.
- One response must not hold a key twice with different values. All copies
  go to quarantine as `duplicate_key`, and the key keeps its previous
  version. Identical copies keep one row.
- `gridpipe replay` takes files or folders and reads the fetch time from
  each path. A file without a time in its path needs `--fetched-at`, and
  then only one file is allowed. Files are loaded in fetch-time order.
  Symbolic links, missing files, another source's folder and fetch times
  more than 5 minutes ahead are refused. Anything refused is refused before a
  run is recorded.

## Consequences

- **V004 has a size guard.** Above 1,500,000 bronze rows it refuses to run
  inside the pipeline job and asks for a manual run (RUNBOOK). It rewrites every
  row under a lock, which grows with the data.
- **Undoing it needs a script.** The old code does not write `fetched_at`,
  which cannot be empty, so a code revert alone breaks loading.
  `scripts/undo_v004.sql` is tested and described in the RUNBOOK.
- **A value that comes back adds a row.** Bronze grows a little faster,
  carbon forecasts most of all.
- **Known limits.**
  1. Suppose A is stored, the fetch that saw B fails or is quarantined (its
     raw file is kept), and the next fetch sees A again. That fetch stores
     nothing, because A has not changed. Replaying the B file later makes B
     the newest version. Any next fetch of that key puts it right; a key that
     is no longer inside the look-back needs the backfill. Rule: **after any
     replay, run a backfill of the UK days the replayed data covers.** A test
     documents this.
  2. A, B, A inside the same second: the third value has the same
     `(key, fetched_at, hash)` as the first, so it is not stored, and B stays
     the newest. A test documents this.
  3. Single files loaded out of time order in separate calls can leave an
     older value newest (a later file that looks unchanged stores nothing).
     One call, or one folder, sorts its files by fetch time. A test documents
     this.
- **Replay is stricter.** A plain file needs `--fetched-at`. `scripts/dbt_ci.sh`
  replays its samples one file at a time for that reason.
- **Changing the hashed columns needs no hash migration.** The hash is no
  longer what decides whether a row is new.
- **Silver stays one scan.** Silver still reads `max(_bronze_id)` of its own
  table on each run. An index or a stored high-water value is a follow-up.
