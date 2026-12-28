# gb-grid-pipeline

A data pipeline for live data from the Great Britain electricity grid. Every
hour it loads generation by fuel type, demand, wind forecasts, grid
frequency and regional carbon intensity forecasts into PostgreSQL on Azure.
It keeps every revision of every figure, models and tests the data with
dbt, raises an alert when a run fails, and publishes a status page and the
data files for a dashboard.

- **Status page:** published to GitHub Pages once it is switched on (see [Running it](#running-it))
- **Dashboard:** `dashboard.html` on the same site, five charts of the last 7, 30 or 90 days (see [The dashboard page](#the-dashboard-page))
- **Stack:** Python 3.11, PostgreSQL 16, dbt, GitHub Actions, Azure (Bicep, PostgreSQL Flexible Server, Blob Storage, Entra OIDC)

## How it works

```mermaid
flowchart LR
    subgraph APIs["Public APIs (no key)"]
        E["Elexon Insights<br/>generation, demand,<br/>wind forecasts, frequency"]
        C["NESO Carbon Intensity<br/>regional forecasts"]
    end
    subgraph GHA["GitHub Actions, hourly"]
        R["gridpipe run"]
        D["dbt build<br/>+ freshness"]
        S["gridpipe status"]
    end
    subgraph AZ["Azure"]
        B[("Blob Storage<br/>raw responses")]
        P[("PostgreSQL 16<br/>bronze, silver, gold")]
    end
    E --> R
    C --> R
    R -->|exact bytes, gzip| B
    R -->|new versions only| P
    P --> D --> P
    P --> S --> GP["Status page<br/>GitHub Pages"]
    GHA -->|run fails| I["GitHub issue"]
```

**One idea holds it together: bronze is a log of versions.** Each row
stores the time the API answered (`fetched_at`) and a hash of its values.
`(key, fetched_at, hash)` is unique.
- A row is stored only when its values differ from the version that was current at that fetch time. The same figure fetched again adds nothing, so re-runs change nothing.
- A revised figure adds exactly one new row. A figure that changes back (A, then B, then A again) adds a row too.
- Silver keeps, for each key, the version fetched last. A response loaded late (a replay of an old file) is placed at its own fetch time, so it cannot replace a newer value (except a few cases, see the Replay part of RUNBOOK → Quarantine).

Every hour the pipeline looks again at recent data, so it catches late
revisions: 7 days for generation and demand, 24 hours for wind forecasts,
2 hours for carbon forecasts, 1 hour for frequency. Carbon counts back from
the time of the last run; the other sources count back from the newest data
already loaded, not from the clock, so a feed that is late by up to 14 days leaves no gap.
Unchanged rows are skipped, so this is cheap.

### One run

```mermaid
sequenceDiagram
    participant GH as GitHub Actions
    participant AZ as Azure
    participant PG as PostgreSQL
    participant API as Elexon + NESO
    GH->>AZ: sign in with OIDC (no stored secret)
    GH->>AZ: open the DB firewall for this runner's IP only
    GH->>PG: migrations
    loop each source, each window
        GH->>API: fetch (retries on 429, 5xx, timeouts)
        GH->>AZ: save raw response to Blob
        GH->>PG: insert new versions, quarantine bad records
    end
    GH->>PG: dbt build (silver, gold, 44 tests)
    GH->>PG: dbt source freshness
    GH->>GH: status page, alert or recover
    GH->>AZ: close the firewall rule
```

## Data

| Source | What | Grain |
| --- | --- | --- |
| Elexon FUELHH | Generation by fuel type (20 types, including 10 interconnectors and pumped storage), MW | half hour × fuel |
| Elexon demand outturn | National demand (INDO) and transmission demand (ITSDO), MW | half hour |
| Elexon WINDFOR | Wind generation forecasts, every publish kept, MW | publish × hour |
| Elexon FREQ | Grid frequency, Hz | 15 seconds |
| NESO Carbon Intensity | Forecast gCO2/kWh and generation mix for 14 regions + England, Scotland, Wales, GB | half hour × region |

### Gold tables

| Table | One row per |
| --- | --- |
| `gold_generation_halfhourly` | half hour: generation mix, net imports, wind and renewable share, demand |
| `gold_daily_summary` | UK day: half hours present vs expected, MWh, wind share, peak demand, GB carbon, frequency excursions |
| `gold_wind_forecast_error` | day × forecast horizon: mean absolute error and bias of wind forecasts |
| `gold_frequency_halfhourly` | half hour: min, max and mean Hz, seconds outside 49.8–50.2 Hz |
| `gold_carbon_regional_daily` | day × region: mean, min and max forecast carbon intensity |

### Dashboard data

`gridpipe status --out site` also writes `site/data/*.json`, so the published
site carries the gold numbers, and [the dashboard page](#the-dashboard-page)
reads them. The files are plain JSON in one object each:
`generated_at`, `columns`, `rows` (a list per row, in column order), `attribution` and `changes`.
Every file carries its own licence text, because a file can be fetched on its own.
`NaN` has no JSON form and is written as `null`.

| File | Rows | Source |
| --- | --- | --- |
| `meta.json` | one object | what exists: days present, incomplete (fewer half hours or fuel types than expected) and missing; regions; per file rows, period covered, sources and whether its table was missing; `export_error` |
| `daily_summary.json` | every UK day | `gold_daily_summary` |
| `wind_forecast_error_daily.json` | every day × 4 horizons | `gold_wind_forecast_error` |
| `carbon_regional_daily.json` | every day (and about 4 forecast days) × 18 regions | `gold_carbon_regional_daily` |
| `halfhourly_90d.json` | every half hour of the last 90 UK days | `gold_generation_halfhourly`, with the GB carbon forecast from `silver_carbon_regional` |
| `frequency_halfhourly_90d.json` | every half hour of the last 90 UK days | `gold_frequency_halfhourly` |

- The export reads **only** gold and `silver_carbon_regional`, never bronze,
  `ops.quarantine` or raw responses. It runs in one `REPEATABLE READ READ ONLY`
  transaction with a 60 s statement timeout, so the files agree with each other.
- "Last 90 days" starts at UK midnight of (UK today − 89 days). That bound is
  worked out in Python for its own date and passed to the queries, so a clock
  change does not cut off half hours (a test covers 22 Jan 2027, whose window starts
  on the 50-period day 25 Oct 2026).
- If the export fails, the status page is still written and the run still
  passes, but the headline says "Dashboard data was not updated (category)" (see
  the [runbook](docs/RUNBOOK.md#the-status-page-says-dashboard-data-was-not-updated)).
  A table that does not exist gives an empty file with `missing: true`.
- Size: about 0.7 MB in all (190 kB compressed) for 100 days; the 90-day files are
  the largest. See [decision 0008](docs/decisions/0008-dashboard-data-is-published.md).

### The dashboard page

`dashboard.html` (with `dashboard-core.js`, `dashboard.js` and `dashboard.css`, after
`status.css`) is a
static page next to `index.html`; the masthead of each links to the other. It asks the
site for `status.json` and `data/*.json` and nothing else (the content security policy is
the same as the status page's, and there is no inline script or style).

- **Five charts:** the generation mix with demand; wind share over forecast carbon
  intensity on one time axis; carbon intensity by region (ranked); wind forecast error by
  horizon; time outside 49.8-50.2 Hz. Each has a short text alternative (three or four
  sentences), a readout for hover, touch and the arrow keys, and a "Show these numbers as a
  table" table.
- **Range:** 7, 30 or 90 days (default 30), kept in the address as `#d=7`, `#d=30`, `#d=90`.
  The axis never starts before the first day that has data (`meta.days.first`), so with
  3 days of data the 90-day view shows 3 days, a note says "Data starts 13 Dec", and the
  headline says "in the 3 days since 13 Dec". Only days after that can be "missing".
- **What the numbers are.** The page's calculations and sentences live in
  `dashboard-core.js` (no DOM, tested in node: `tests/js/dashboard_core.test.mjs`).
  GB carbon intensity is one figure everywhere: the mean of all half hours that exist,
  so today counts up to now. The regional chart leaves today out (its daily rows average
  the whole day's forecast) and says "finished days". Frequency seconds are "about", from
  15-second readings; a day whose readings cover less than 99% of its half hours is drawn
  as partial, a day with none as a gap, and neither is called "all day".
- **Gaps are drawn, not hidden.** A missing day is a faint band with a dashed stub,
  a day the data checks flagged as incomplete is hatched with a diamond, and today is a
  dashed outline ("so far"). None of them relies on colour alone.
- **States:** loading; "No data to show yet."; "Dashboard data could not be updated."
  (the export failed: the page shows only that headline until the next good run, with
  no copy of older data); "Dashboard data could not be loaded." (`meta.json` did not
  load); and "Data is being updated. Reload in a minute." on a chart whose file is from a
  different hour than `meta.json` (the page retries once first). A page whose data
  is in another format (`schema_version`) or fails to draw shows "Dashboard data could not be
  loaded." The credit lines always show. A banner shows the
  pipeline verdict when it is a warning or a problem, and "No update for N hours." when the
  data is over 2 hours old.
- **Prices:** there is no price chart and no price code yet. When market files exist
  (a later change), the page will show a price slot only if `meta.files` lists them.
- **Limit:** a lasting export failure keeps the run green and opens no issue: only the
  status page headline (a warning) and a `::warning::` line in the log show it. Failing
  the run after the page is uploaded needs a workflow change, which is left to a later
  workflow change that you approve by name.
- Carbon intensity is always labelled a NESO forecast. Wind share is of
  transmission-metered generation (most solar is not included).

### Numbers

From the recorded real API responses used in the tests (9 Dec 2026 and the two 2026 clock-change days):

| | |
| --- | --- |
| Generation rows on a normal day | 960 (20 fuel types × 48 half hours) |
| Half hours on 29 Mar 2026 / 25 Oct 2026 | 46 / 50, both passing the period-count test |
| Wind share of metered generation, 9 Dec 2026 | 37.1% |
| Peak national demand, 9 Dec 2026 | 40,463 MW (half hour 36, 17:30) |
| Fuel types that go negative (flows out of GB) | 11: every interconnector plus pumped storage |
| Tests | 527 pytest tests, plus 2 that need pwsh; dbt: 40 data tests + 4 unit tests |

From live runs: *pending the first week in Azure* (rows per day, run time,
revisions caught, test pass rate). These come from the status page's
`status.json`.

## Data quality

| Check | Where | Fails the run? |
| --- | --- | --- |
| Records that cannot be parsed (missing field, wrong type, settlement period that breaks UK clock rules, impossible frequency) | ingest → `ops.quarantine` with a reason | no. Each bad record is stored once, with a count of how often it was seen; the status page counts each record once |
| Unique keys, not null, value ranges, accepted values | dbt | yes |
| Generators never negative (interconnectors and pumped storage may be) | dbt | yes |
| Every day has exactly 46, 48 or 50 half hours | dbt | warning: the day shows `is_complete = false` |
| A source is missing more than 4 half hours on one of the last 2 finished UK days (`max_missing_periods_per_day`) | dbt | yes |
| Every half hour reports as many fuel types as that UK day or the day before | dbt | warning: the day shows `is_complete = false` |
| Demand is above 0 in every half hour | dbt | warning: the day shows `is_complete = false` |
| No recent day missing | dbt | yes |
| A fuel type Elexon adds later | dbt | warning |
| Frequency outside 49.5–50.5 Hz (a real grid event) | dbt | warning |
| No new rows for 6 h (wind forecasts 12 h) | dbt source freshness | yes |
| No new NESO carbon forecasts for 2 h | dbt source freshness | warning: NESO's beta service can pause for days, which we cannot fix |

Warnings do not fail the run; the status page lists them. A big gap fails
the run only on the last 2 finished UK days. If Elexon never fills an older
gap, it stays a warning (and that day stays `is_complete = false`) instead of
failing every run.

Fuel types are compared with the most reported in one half hour that day or
the day before, so a fuel type missing two days in a row is flagged on the
first day only.

Failing dbt tests store their rows in schema `dq_failures`. Every test and
model result is kept in `ops.dbt_test_results` for a pass-rate history, and a
model that could not be built shows on the status page.

## Running it

**In Azure:** see [docs/AZURE_SETUP.md](docs/AZURE_SETUP.md). One script
(`infra/deploy.ps1`) creates everything. Then `gridpipe setup-pipeline-login` and
`gridpipe set-github-login` give GitHub the pipeline's own database login, which
is not an admin (the admin password stays on your computer; see
[docs/AZURE_SETUP.md](docs/AZURE_SETUP.md)). Then run the *Pipeline* workflow
once, plus a backfill.

**To publish the status page** (each step is yours to do; nothing is published
until step 3). First look at it on your computer:

```bash
uv run gridpipe --env-file .env.pipeline status --out site     # after the switch
uv run gridpipe --env-file .env.azure status --out site        # before the switch (`status` only reads)
python -m http.server -d site          # then open http://localhost:8000
```

Before the switch `.env.pipeline` does not exist yet, so use `.env.azure`. After
it, use `.env.pipeline`.

In the browser's developer tools, the Network tab must show only requests to
`localhost` (no fonts from other sites), and the Console must show no
"Content Security Policy" errors. Then:

1. Settings → Pages → Source: **GitHub Actions**.
2. Settings → Environments → `github-pages` → deployment branches: only `master`.
3. Settings → Secrets and variables → Actions → Variables: set
   `STATUS_PAGE_ENABLED` to `true`.

The next hourly run publishes the page. The page shows only counts, times,
test and table names, the failed part of a run with a fixed category, and the
database size. It loads nothing from other sites.

**When something breaks:** [docs/RUNBOOK.md](docs/RUNBOOK.md).

**Locally**, with PostgreSQL 16 and [uv](https://docs.astral.sh/uv/):

```bash
uv sync
cp .env.example .env            # fill in PG* settings
uv run gridpipe --env-file .env migrate
uv run gridpipe --env-file .env run
uv run gridpipe --env-file .env backfill --start 2026-12-01 --end 2026-12-07
DBT_PROJECT_DIR=dbt DBT_PROFILES_DIR=dbt uv run dbt build
```

`dbt` reads the same `PG*` variables, so export them (or source `.env`) in
your shell first.

**Tests** (they never call the live APIs; they use recorded responses):

```bash
# database tests run only when PGDATABASE ends with _test
PGDATABASE=gridpipe_test uv run pytest      # CI sets GRIDPIPE_REQUIRE_DB=1: no database = fail, not skip
PGDATABASE=gridpipe_test scripts/dbt_ci.sh     # all samples, then dbt build
```

**Docker:**

```bash
docker build -t gb-grid-pipeline .
docker run --rm --env-file .env.pipeline -e GRIDPIPE_STORE=local -v "$PWD/data:/app/data" gb-grid-pipeline run
```

This command writes to the production database with the pipeline login
(`.env.pipeline`; never `.env.azure`, which the guard refuses after the switch).
For a test, point `--env-file` at a local database instead. The hourly workflow runs
one job at a time, and a container run does not follow that rule, so it can write production data
at the same time as the workflow. `--trigger manual` only marks the run as
manual in the run history. It does not stop two runs at once: `run` takes
no lock. If you must, run it only when the Actions tab shows no run in
progress, and not near the hourly start. The hourly run starts at minute 17 (minute 23 once PR #11 is merged), and also at minute 53 if the Cloudflare fallback in PR #16 is deployed. A run can take several minutes. A container run with
`GRIDPIPE_STORE=local` against Azure also keeps no raw copy in Blob
storage, so those rows could not be replayed from raw files.

A container cannot use your `az login`, so it cannot reach Azure Blob Storage.
`GRIDPIPE_STORE=local` keeps the raw files in `./data` instead. On Linux the
`./data` folder must be writable by the image's user (uid 10001), for example
`mkdir -p data && sudo chown 10001 data`.

## Repository map

| Path | What |
| --- | --- |
| `src/gridpipe/` | the `gridpipe` CLI: sources, HTTP client, loader, ingest flow, status page, dashboard data export (`export.py`) |
| `src/gridpipe/migrations/` | versioned SQL for the `ops` and `bronze` schemas |
| `dbt/` | silver, intermediate and gold models, tests, the fuel type seed |
| `tests/` | pytest suite and recorded API responses |
| `infra/` | Bicep and the deploy and teardown scripts |
| `.github/workflows/` | CI, the hourly pipeline, the sample recorder |
| `docs/decisions/` | short notes on the main design choices |

## Limits

- FUELHH covers transmission-metered generation. Most solar is connected to
  local networks and is not in it, so shares are "of metered generation".
- The NESO regional endpoint is marked beta, and regional data has
  forecasts only, no measured values.
- GitHub holds the password of the pipeline's own non-admin login (a secret),
  not the admin's; Entra sign-in is a later step. See
  [decision 0009](docs/decisions/0009-pipeline-has-its-own-database-login.md) and
  [decision 0006](docs/decisions/0006-database-password-now-entra-later.md).

## Data licences

- Contains BMRS data © Elexon Limited copyright and database right 2026.
  [Licence to use BMRS open data](https://www.elexon.co.uk/bsc/data/balancing-mechanism-reporting-agent/copyright-licence-bmrs-data/).
- Carbon intensity forecasts: NESO Carbon Intensity API (<https://carbonintensity.org.uk/>),
  [CC BY 4.0](https://creativecommons.org/licenses/by/4.0/). Changes were made: the forecasts
  are matched to half hours and averaged by day.
- Supported by National Energy SO Open Data, under the
  [NESO Open Data Licence](https://www.neso.energy/data-portal/NESO-open-licence).
- This is an independent project, not endorsed by Elexon or NESO.
