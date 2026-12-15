# 0003. Silver loads only new rows, picked by bronze id

> **Updated by [0007](0007-versions-ordered-by-fetch-time.md).** "Newest" now means the newest `fetched_at`, not the highest `id`. A run still starts from keys with a bronze `id` above silver's highest `_bronze_id`, but picks each key's newest version with a lookup by `fetched_at`, so a replay of an old file cannot replace a newer value.

**Status:** accepted, 13 Dec 2026

## Decision

Each silver model is incremental with `delete+insert` on its key. A run
reads only bronze rows with `id` above the highest `_bronze_id` already in
the model, keeps the newest version of each key among them, and replaces
the old row.

## Why this is safe

Bronze `id` only goes up, so a newer version always has a higher id. The
one way this could break is two runs inserting at the same time, where a
lower id could commit after a higher one has been read. The workflow's
concurrency group allows one run at a time, so that cannot happen.

## Gold

Gold models re-aggregate a short look-back (7 days; frequency 1 day;
carbon 5 days) instead of tracking changed dates. That is simpler and
covers the revision window. After a backfill of older dates, the workflow
rebuilds gold with `--full-refresh`. The look-back compares UK dates, not
timestamps, so a UK day is never cut in two (in summer, UK midnight is
23:00 UTC the evening before).

## Consequences

- An hourly dbt build touches only new rows in silver.
- A revision older than the gold look-back reaches silver but not gold
  until the next full refresh. Acceptable: the deep look-back is also 7 days.
