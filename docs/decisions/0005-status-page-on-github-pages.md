# 0005. The status page is a static file on GitHub Pages

**Status:** accepted, 13 Dec 2026. Extended by [0008](0008-dashboard-data-is-published.md): the site also publishes the gold data files; everything below about what the status page may show still holds for `status.json`.

## Decision

Each run writes `status.json` from the ops tables and publishes it with
a few static files (page, script, styles, fonts) to GitHub Pages. There is no web server and no API.

## Why

- Nothing to keep running or patch, and nothing to pay for.
- The page cannot be a way into the database: it is plain files.
- It notices on its own when it is stale (older than 2 hours) and says so,
  even if the pipeline has stopped completely.

## What it may show

The page is public, so it holds counts, times, test and table names, and the
database size. No raw records, no quarantined data, and **no error text**: a
failed run shows only which part failed and one of a few fixed categories
(`gridpipe.errors`), each with a fixed sentence. The text is chosen from the
type of the error when it happens, so an error message that names a server, a
URL or a value cannot reach the page (tested: the raw message appears nowhere
in `status.json`).

The page asks no other site for anything. The fonts (Barlow, SIL Open Font
License) are files on the same site, and a content security policy
(`default-src 'none'`, then `'self'` for scripts, styles, fonts and data)
blocks any other request, inline script or inline style. So the page's own
script and styles are separate files, and the data licences' credits are part
of `status.json`.

The headline ("Running normally", "Some data has stopped arriving", ...) is
decided in Python when `status.json` is built, so every rule has a test. The
page adds only the rule that needs the reader's clock: the page itself is
older than 2 hours.

## Consequences

- Publishing needs a one-off switch by the owner: turn on Pages and set
  `STATUS_PAGE_ENABLED=true`. Until then nothing is published.
- If the run fails before reaching the database, no new page is built; the
  old page stays up and turns stale after 2 hours, and the issue alert fires.
