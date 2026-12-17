# 0001. Bronze is a log of versions

> **Updated by [0007](0007-versions-ordered-by-fetch-time.md).** The unique rule is now `(key, fetched_at, record_hash)`, a row is stored when its values differ from the version current at that fetch time, and silver keeps the version fetched last, not the highest `id`.

**Status:** accepted, 13 Dec 2026

## Context

Elexon revises figures after first publishing them. The pipeline asks for
overlapping windows every hour (a look-back), so most rows arrive many times.
Two needs pull in different directions: re-running a window must change
nothing, but a revised figure must not be lost.

## Decision

Each bronze row stores `record_hash`, a sha256 of its **value** columns.
The table has `UNIQUE (key columns, record_hash)` and every insert is
`ON CONFLICT DO NOTHING`.

- Same figure again → same hash → nothing is added.
- Revised figure → new hash → one new row. The old one stays.

Silver (dbt) keeps the newest version of each key, by bronze `id`.

## Consequences

- Re-runs, overlapping windows and backfills are safe by construction.
- Revisions are measurable: the status page counts keys with more than one
  version in the last 7 days.
- Bronze grows with every revision. Forecast sources (carbon intensity)
  revise often, so they grow fastest. Fine at this scale; a retention job
  would be the next step.
- Changing which columns are hashed changes every hash. That needs a
  one-off migration, not a code change alone.
