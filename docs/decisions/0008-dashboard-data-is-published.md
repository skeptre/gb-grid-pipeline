# 0008. The dashboard data is published as static JSON

**Status:** accepted, 15 Dec 2026. Extends 0005. The page decisions were added with the page.

## Context

0005 says the public site holds only counts, times and names. A dashboard needs
the numbers themselves: generation, demand, carbon intensity, frequency. These
come from open data (Elexon BMRS, NESO) that may be reused with credit, and the
project's value is that it shows them.

## Decision

- `gridpipe status --out` also writes `site/data/*.json` (files and columns in the README).
  It is the same step and the same Pages upload, so no workflow changes.
- **What may be published:** only the gold tables, plus the GB carbon forecast from
  `silver_carbon_regional`. The export never reads bronze, `ops.quarantine`,
  raw responses or any setting that names a server (tests check the SQL and look for
  a connection-setting marker in the files). 0005's rules still apply to `status.json`:
  no error text, only a fixed category.
- **Licences travel with the data.** Each file carries the credits it needs (BMRS;
  NESO CC BY 4.0 with "Changes were made"; the NESO Open Data Licence for carbon files;
  "not endorsed by Elexon or NESO") and a `changes` sentence. A file fetched on
  its own is still correctly credited. Nothing suggests an official status.
- **One snapshot.** All queries run in one `REPEATABLE READ READ ONLY` transaction
  with a 60 s statement timeout, so a slow query is an error and not a stuck step.
- **The window is computed per date.** "Last 90 days" starts at UK midnight of
  (UK today − 89), converted to UTC with `london_midnight_utc`. "Today's midnight minus
  89 x 24 h" is an hour wrong across a clock change (ADR 0004).
- **A failed export never blocks the page, and never hides.** Any `Exception` is caught.
  The traceback goes to the CI log, the category (`database`, `timeout`, `io`, `other`)
  goes into `status.json` and `meta.json`, the job stays green, and the headline gets
  the line "Dashboard data was not updated (category)": an `ok` headline becomes
  `warn`, a worse one stays as it was. A missing table gives `rows: []` and `missing: true`.
- **The page is static and reads only `status.json` and `data/*.json`.** `dashboard.html`
  has the same content security policy as `index.html`, no inline code, no library, and
  puts every value into the page as text. Only `meta.json` and `status.json` are fetched
  with `no-store`; each data file is fetched with `?v=<meta.generated_at>` and one retry,
  and is accepted only if its `generated_at` equals `meta.json`'s.
- **A failed export shows only the headline.** The deploy has no data files then, and the
  page shows "Dashboard data could not be updated." until the next good run. There is no
  copy of the last good data (the user decided this; a copy would be older data under a
  fresh page).
- **Gaps and flagged days are drawn,** from `meta.days`, never filled or dropped. The wind
  forecast error chart keeps the mean of the day, with nothing hidden.
- **No price yet.** The page has no price code. When market files exist, it will add a price
  slot only if `meta.files` lists them (a later change).
- **The axis starts at the first day with data.** `max(range start, meta.days.first)`: nothing
  before it is drawn or called missing, the headline says "in the N days since {first}" when
  the data covers fewer days than the range, and a note says "Data starts {first}". Chart 3
  and 4 readouts give the number of days used.
- **One carbon average, and frequency coverage.** GB carbon is the mean of all half hours that
  exist (today counts up to now). Regional rows of today are left out, because they average
  the whole day's forecast. Frequency days compare `readings` with half hours x 120; partial
  days and days with none are marked, never "all day", and seconds are "about" (15-second readings).
- **Calculations are testable.** They live in `dashboard-core.js` (no DOM, one global), loaded before
  `dashboard.js` from the same origin, so the CSP is unchanged. node tests run from pytest.
- **Known limit.** A lasting export failure stays green (see the README). Failing the run after the
  upload is a workflow change, decided separately.
- `meta.json` holds no pipeline or dbt state. The page reads `status.json` for the
  verdict, so there is one source of truth.

## Consequences

- The site grows by about 0.7 MB (190 kB compressed) per deploy, measured on 100 synthetic
  days. The 90-day half-hourly files are over 80% of it. Longer history would need a
  different layout (for example one file per month).
- GitHub Pages may serve files up to about 10 minutes old, so a reader can get files from
  two different hours. Every file has `generated_at`, and the page checks that they match and retries once.
- Region names reach the page from the data. The page must treat them as text, never as HTML.
- Each deploy replaces the whole site. After a failed export the site has no data files
  (only `meta.json` with the error) until the next hourly run succeeds.
- Adding a published column means adding it to `export.py` and to the gold model; the
  column test fails if the two drift apart.
