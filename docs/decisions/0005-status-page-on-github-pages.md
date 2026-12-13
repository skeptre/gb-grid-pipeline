# 0005. The status page is a static file on GitHub Pages

**Status:** accepted, 13 Dec 2026

## Decision

Each run writes `status.json` from the ops tables and publishes it with one
static `index.html` to GitHub Pages. There is no web server and no API.

## Why

- Nothing to keep running or patch, and nothing to pay for.
- The page cannot be a way into the database: it is plain files.
- It notices on its own when it is stale (older than 2 hours) and says so,
  even if the pipeline has stopped completely.

## What it may show

The page is public, so it holds counts, times and test names only. No raw
records, no quarantined data, and the database server name is removed from
error messages (tested).

## Consequences

- Publishing needs a one-off switch by the owner: turn on Pages and set
  `STATUS_PAGE_ENABLED=true`. Until then nothing is published.
- If the run fails before reaching the database, no new page is built; the
  old page stays up and turns stale after 2 hours, and the issue alert fires.
