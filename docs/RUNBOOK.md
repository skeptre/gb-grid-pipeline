# Runbook

What to do when the pipeline raises an alert. Each section: what you see,
what it means, what to do.

```mermaid
flowchart TD
    A["Issue: Pipeline failing since ..."] --> B["Open the run log<br/>(link in the issue)"]
    B --> C{"Which step is red?"}
    C -->|"Sign in / firewall /<br/>Wait for the database"| D["Azure side:<br/>see 'Database unreachable'"]
    C -->|"Apply database<br/>migrations"| M["A refusal or a lock:<br/>see 'Apply database migrations is red'"]
    C -->|"Load new data"| E["An API or a parser:<br/>see 'A source failed'"]
    C -->|"Build and test<br/>the models"| F["A data test failed:<br/>see 'Data test failed'"]
    C -->|"Check data freshness"| G["No new rows for hours:<br/>see 'Stale data'"]
```

The alert is one GitHub issue with the label `pipeline-failure`, assigned
to the repository owner. Later failures add comments to it. The next
successful normal run closes it (a backfill does not), so a closed issue
means a later run worked. After
"no new data for 14 days", a backfill may still be needed.

Useful queries (connect with the settings in `.env.pipeline`). **Every query and
command in this runbook uses `.env.pipeline`, the pipeline's own login**, so the
objects it makes belong to the login that the hourly run uses. The only two
exceptions are `setup-pipeline-login` and `set-github-login --to admin`: they
need the admin. Why this matters: the login owns the tables, so a trigger or
function it adds there would run with the admin's rights the next time the
admin touches those tables (see ADR 0009). That is why admin work on them goes
through `.env.pipeline`. Before the switch (see "Switch
to the pipeline login") that file does not exist yet. Until then, read with
`.env.azure` and write nothing; the setup repairs anything the admin made.

```sql
-- The last runs
SELECT run_id, started_at, trigger, status, rows_inserted, error_message
FROM ops.pipeline_runs ORDER BY started_at DESC LIMIT 10;

-- error_message lists each failed part as "<part> [<category>]: <text>", for example
--   fuelhh [api_error]: 2 of 4 windows failed, 2 skipped after 2 failures in a row; first: ...
-- Categories: api_error (the data service did not answer), bad_response (it sent a shape
-- the pipeline does not understand), storage (the raw file could not be saved), database,
-- interrupted (cancelled), gap (no new data for 14 days), other. Parts: a source name,
-- run (the whole run) or forced (the alert test). The status page shows only the part
-- and the category, never the text.

-- What each API call returned in the last run
SELECT source, window_start, window_end, rows_fetched, rows_inserted, rows_quarantined
FROM ops.ingest_batches
WHERE run_id = (SELECT max(run_id) FROM ops.pipeline_runs) ORDER BY batch_id;
```

## A source failed ("Load new data" is red)

**You see:** the run summary line `FAILED: <source>: FetchError: ... HTTP 503`
(or a timeout).

**It means:** one API kept failing after 4 tries. The other sources still
loaded, and dbt still ran for them. The failed source's watermark did not
move, so the next run asks for the same data again.

A source loads its time windows closest to now first (for Elexon sources that
is newest first; for carbon the window containing now comes first). A window that fails does not
stop the others, so the newest data still loads even when an older window
fails. The watermark moves only when every window worked, so the next run asks
for the whole range again. After 2 failed windows in a row the source stops,
and the error says how many windows were skipped (for example `2 of 4 windows
failed, 2 skipped after 2 failures in a row; first: ...`).

**Do:** usually nothing. Elexon and NESO have short outages; the next hourly
run catches up through its look-back. If it fails for more than a few hours,
check the API in a browser:
- `https://data.elexon.co.uk/bmrs/api/v1/datasets/FUELHH?settlementDateFrom=<today>&settlementDateTo=<today>&format=json`
- `https://api.carbonintensity.org.uk/regional`

The watermark is the newest data time that was loaded (forecasts: the run
time), so a late feed is asked for again from where its data stopped.

If a source has had **no new data for 14 days** (its watermark is older than
14 days), the run fails with `no new data for 14 days: the feed may be down or
the pipeline did not run; if data is missing, run gridpipe backfill`. A normal run only goes back
14 days. Run the workflow by hand with `backfill_start` / `backfill_end` set
to the missing dates (about one month per run; `freq` on its own) and
`sources` set to that source. Start the next run only after the previous one
finished green; GitHub keeps only one waiting run. The Azure sign-in in a
run lasts about an hour (assumption), and after that saving raw files may
fail. Known limit: this
alert closes itself on the next good run, also when a backfill is still
needed. An outage of 7 to 14 days loses nothing, because everything since the
watermark is fetched.

**If the error is `PayloadError`:** the API changed the shape of its
response. Download one response, compare it with the recorded sample in
`tests/fixtures/`, and update the parser in `src/gridpipe/sources/`.

## Apply database migrations is red

**You see:** red at "Apply database migrations". The steps after it (load, dbt,
freshness, status) are skipped. Read the last lines of the step's log. Three
causes:

| Message | Meaning | Fix |
| --- | --- | --- |
| `error: this database now belongs to the pipeline login ...` (exit code 2) | The run-time guard. The run signed in as someone other than the pipeline login, or as a login that can create roles. Usually a GitHub secret or variable was put back by hand, or `deploy.ps1` was run while GitHub held the admin | See [The run-time guard](#the-run-time-guard). Do not edit the comment by hand. Run `set-github-login --to pipeline` (workflow disabled), or go back on purpose |
| `bronze is large; disable the Pipeline workflow and run the migration from your computer` | The V004 size guard (more than 1,500,000 bronze rows) | [A large bronze](#a-large-bronze) |
| A lock timeout (`lock timeout` or `canceling statement due to lock timeout`) in V005 | Something held a lock on `ops.quarantine` for 30 seconds. Nothing was changed | Wait for the next hourly run. If it repeats, check that no laptop run or `psql` session is open, then see [Before and after merging the quarantine change (V005)](#before-and-after-merging-the-quarantine-change-v005) |

## Database unreachable

**You see:** red at "Sign in to Azure", "Open the database firewall" or
"Wait for the database".

| Step | Likely cause | Fix |
| --- | --- | --- |
| Sign in to Azure | Federated credential does not match | The credential trusts `master` only. Rerun `infra/deploy.ps1` if the branch or repo name changed (read [Running the script again](AZURE_SETUP.md#running-the-script-again) first) |
| Open the database firewall | The identity lost its role, or the server is gone | Add the role back in the portal: server → Access control (IAM) → Add role assignment → the custom role whose name starts with "GB Grid Firewall Operator" → the app `gh-gb-grid-pipeline`. For the blob role, do the same on the storage account with "Storage Blob Data Contributor". If the server is gone, run `infra/deploy.ps1` (last resort; it makes a new password). Read [Running the script again](AZURE_SETUP.md#running-the-script-again) first |
| Open the database firewall | `not a public IPv4 address` | The IP lookup (ipify) gave a bad reply. Re-run the workflow |
| Wait for the database | The server is stopped | `az postgres flexible-server start -g rg-gb-grid -n <server>`. Azure also restarts a stopped server by itself after 7 days |

## "Close the database firewall" is red

The step asks Azure again and again (about 10 minutes at most) until the
rule is gone. Red means the rule may still be open, so check it now:

```powershell
az rest --method get --url "https://management.azure.com/subscriptions/<subscription-id>/resourceGroups/rg-gb-grid/providers/Microsoft.DBforPostgreSQL/flexibleServers/<server>/firewallRules?api-version=2024-08-01" --query "value[].name" -o tsv
```

Delete every rule that starts with `gha-` (the same URL with
`/<rule name>` added, and `--method delete`). If you do not, the next run's
clean-up step removes them before it opens its own rule.

A run that is cancelled or that hits its time limit also opens (or comments
on) the failure issue, not only a run that fails.

A cancel can also cut the close step short, and then the rule stays open. The
next run's clean-up step removes it. If you do not want to wait for the next
run, delete it yourself as above.

## Data test failed ("Build and test the models" is red)

**You see:** `FAIL` lines for one or more tests in the dbt log. The status
page lists the tests that did not pass. `WARN` lines do not fail the run;
they show on the status page. Only three warnings also set
`is_complete = false` for that day in `gold_daily_summary`: a missing half
hour, a half hour with too few fuel types, and demand that is 0 or missing.
Other warnings (frequency limits, a new fuel type) do not.
A source with no rows at all on a finished day is not a gap for the big-gap
check: `assert_no_missing_recent_days` catches it and fails the run.

**A model could not be built.** The status page then says "Data loaded, but N
models could not be built" and names them. dbt skipped every test that depends
on those models, so the test counts alone look fine. The reason is in the dbt
log of the "Build and test the models" step. The results are also stored:

```sql
SELECT unique_id, status, message FROM ops.dbt_test_results
WHERE resource_type IN ('model', 'seed', 'snapshot') AND status IN ('error', 'runtime error')
ORDER BY ran_at DESC LIMIT 10;
```

The page's test counts and pass rate cover tests and unit tests only. Models,
seeds and snapshots are counted apart. Fix the model, then run the workflow again.

**It means (for a failing test):** the data broke a rule. Every failing test saves its rows in
schema `dq_failures`, one table per test, named after the test:

```sql
SELECT * FROM dq_failures.assert_expected_periods_per_day;
```

| Test | Meaning | Fix |
| --- | --- | --- |
| `assert_expected_periods_per_day` (warning) | A day has missing (or extra) half hours. The day shows `is_complete = false` | Backfill that date. If Elexon never publishes the half hour, there is nothing to do: the warning ends after 8 days |
| `assert_no_large_gap_per_day` | One source is missing more than 4 half hours (`max_missing_periods_per_day`) on one of the last 2 finished UK days | Look at quarantine first (below), then backfill that date. Only the last 2 finished UK days are checked, so a gap Elexon never fills fails runs for at most 2 days. After that it is the warning above and `is_complete` stays false |
| `assert_fuel_coverage_per_period` (warning) | A half hour has fewer fuel types than that UK day or the day before had at most | Look at quarantine for that fuel type, then backfill that date. A fuel type missing two days in a row is flagged on the first day only |
| `assert_demand_present_per_period` (warning) | Demand is 0 or missing in a half hour of a finished day | Wait: the newest values are often filled in later. If it stays, backfill that date |
| `assert_no_missing_recent_days` | A whole recent day has no data | Backfill that date |
| `non_negative_...` | A generator reported negative MW | Check whether a new fuel type should be a flow (`is_flow`) in `dbt/seeds/fuel_types.csv` |
| `relationships_..._fuel_types` (warning) | Elexon added a fuel type | Add it to `dbt/seeds/fuel_types.csv` |
| `unique_combination_...` | Two rows for one key | A bug in a silver model; rebuild with `dbt build --full-refresh --select <model>` after fixing |

## Stale data ("Check data freshness" is red)

**You see:** `ERROR STALE freshness of bronze.<table>`.

**It means:** no new rows arrived for that source for 6 hours (12 for wind
forecasts), even though the runs themselves worked. The API is up but
serving old data, or every response repeats what is already stored.

The status page shows the same limits. A source turns amber ("late") after 2
hours without new rows (6 for wind forecasts), and red ("stopped") after 6
(12). Red also changes the headline to "Some data has stopped arriving", so the
page does not say "Running normally" while data is missing. Amber is a warning
only.

**Do:** check the source's newest period on the status page and in the API.
If the API really has nothing new, wait. If it does, look for rows in
quarantine (below).

**Regional carbon intensity only warns.** NESO's carbon service is a beta.
From 17 to 22 Dec 2026 it published nothing new while every request
succeeded, and 25 runs failed for a fault we could not fix. So this source
has no fail limit: after 2 hours without new rows it is amber ("late"),
however long the pause lasts, and the run stays green. The status page says
"This source only warns". If the pause lasts more than a day, check
<https://carbonintensity.org.uk/> before looking at our side.

## Quarantine is filling up

**You see:** the status page shows records set aside in the last 24 hours.

```sql
SELECT reason, count(*) AS records, sum(seen_count) AS times_seen,
       min(quarantined_at) AS first_seen, max(last_seen_at) AS last_seen
FROM ops.quarantine GROUP BY reason ORDER BY count(*) DESC;
```

Each bad record is stored once, however often the look-back fetches it
again: `seen_count` says how many times it was set aside, `quarantined_at` is
when it was first seen and `last_seen_at` when it was last seen. The status
page counts the different records seen in the last 24 hours.

| Reason | Meaning |
| --- | --- |
| `missing_field:<name>` | The API stopped sending a field |
| `bad_type:<name>` | A field has a new type (for example text instead of a number) |
| `period_out_of_range` / `period_time_mismatch` | Settlement period does not fit the UK clock rules for that date |
| `implausible_value:frequency_hz` | Frequency outside 45-55 Hz, which a working grid never shows |
| `duplicate_key` | One response held the same key twice with different values. Every copy is set aside and the key keeps its previous version. Look at the raw response to see which value is right |

Fix the parser, then load the saved raw responses again. Nothing was lost:
every response is kept in Blob Storage under `raw/<source>/<yyyy>/<mm>/<dd>/`.

**Replay.** The file name shows when the response was fetched
(`hhmmss_<start>_<end>.json.gz`), and `gridpipe replay` reads that time from
the path. So download with the folders kept, and give the folder:

```powershell
az storage blob download-batch --account-name <acct> --auth-mode login --source raw --destination .\raw-copy --pattern "fuelhh/2026/12/09/*"
uv run gridpipe --env-file .env.pipeline replay --source fuelhh .\raw-copy\fuelhh\2026\12\09
```

- A folder is searched for `*.json` and `*.json.gz`.
- A file whose path does not show the time (for example a sample copied out
  of its folder) is refused. For **one** such file, give the time yourself:
  `replay --source fuelhh --fetched-at 2026-12-09T01:17:05Z FILE`.
  `--fetched-at` is refused with more than one file, or with a path that
  already shows the time.
- Replay when no pipeline run is in progress (check the Actions tab).
- Files are loaded in fetch-time order, across everything you list. A
  replay is refused (nothing is written) for a symbolic link, a missing file,
  a path inside the folder of another source (for example a `demand` file
  with `--source fuelhh`), or a fetch time more than 5 minutes in the future.
- **After any replay, run a backfill of the UK days the replayed data
  covers** (Actions → Pipeline → Run workflow, `backfill_start` and
  `backfill_end`). A replay can bring back an older value in one case: the
  API returned A, then B, then A again, but the load of B failed or was
  quarantined, so only its raw file exists. The second A stored nothing (it
  was unchanged). Replaying the B file now makes B the newest value. Any next
  fetch of that key puts it right; a key that is no longer inside the
  look-back needs the backfill. The look-back is 7 days for generation and
  demand; wind forecasts 24 hours;
  frequency 1 hour; carbon 2 hours. For
  carbon forecasts the data covers up to 4 days after the fetch day. For wind
  forecasts (WINDFOR) the days follow `publish_time`, because that is what is
  requested.
- Two smaller limits: A, B, A inside the same second stores the third value
  once only (the three have the same fetch time), and files replayed one per
  call, out of time order, can leave an older value newest. Give the files in
  one call (or one folder) and they are sorted for you.

## Before and after merging the fetch-time change (#13)

This change adds a column to every bronze row (migration V004). It is the one
change here that cannot simply be reverted, and its cost grows with the data.

**When.** Merge it within about 4 weeks of the hourly schedule starting. V004
rewrites every bronze row once, with a lock on all five bronze tables, and
needs about twice the disk until a VACUUM. Locally that is under a second
now, about 14 seconds after a month of data and about 5 minutes after a year.
On the small Azure server it can pass the 45-minute job timeout somewhere
between 3 and 8 months. So above 1,500,000 bronze rows the migration refuses to
run on its own (see "A large bronze" below).

**Settings in your shell without the password on a command line.** In
PowerShell, from the repository folder, read the file into the session:

```powershell
Get-Content .env.pipeline | Where-Object { $_ -match '^\s*[^#\s][^=]*=' } | ForEach-Object {
    $name, $value = $_ -split '=', 2
    Set-Item -Path "Env:$($name.Trim())" -Value $value.Trim()
}
```

`psql` and `gridpipe` then read `PGHOST`, `PGUSER`, `PGPASSWORD` and the rest
from the session. Close the window afterwards. Do not type the password into
a command.

**Use only one file per window.** A value already in the session beats
`--env-file`, so a window that holds the admin's settings would run a command
meant for the pipeline login as the admin. `gridpipe` stops with exit 2 and
says so when it sees that. Do not use this loader for `setup-pipeline-login`
or `set-github-login`: they read their file themselves, in a new window.

### Before merging (read-only)

```sql
-- 4. Bronze size (V004 rewrites every row once)
SELECT relname, n_live_tup FROM pg_stat_user_tables WHERE schemaname = 'bronze' ORDER BY relname;

-- 5. Replays that inserted rows, and whether their path shows the fetch time
SELECT b.batch_id, b.source, b.raw_key, b.created_at, b.rows_inserted,
       b.raw_key ~ '\d{4}[/\\]\d{2}[/\\]\d{2}[/\\]\d{6}_\d{8}T\d{4}Z_\d{8}T\d{4}Z\.json(\.gz)?$'
         AS path_shows_fetch_time
FROM ops.ingest_batches AS b JOIN ops.pipeline_runs AS r USING (run_id)
WHERE r.trigger = 'replay' AND b.rows_inserted > 0
ORDER BY b.created_at;

-- 6. UK days covered by replays whose path does not show the fetch time.
--    These are the days to backfill. WINDFOR is requested by publish time, so
--    its days follow publish_time. Carbon can reach up to 4 days past the fetch day.
WITH flat AS (
  SELECT b.batch_id FROM ops.ingest_batches AS b JOIN ops.pipeline_runs AS r USING (run_id)
  WHERE r.trigger = 'replay' AND b.rows_inserted > 0
    AND b.raw_key !~ '\d{4}[/\\]\d{2}[/\\]\d{2}[/\\]\d{6}_\d{8}T\d{4}Z_\d{8}T\d{4}Z\.json(\.gz)?$'
)
SELECT 'fuelhh' AS source, min(settlement_date) AS first_day, max(settlement_date) AS last_day
FROM bronze.elexon_fuelhh WHERE batch_id IN (SELECT batch_id FROM flat)
UNION ALL SELECT 'demand', min(settlement_date), max(settlement_date)
FROM bronze.elexon_demand WHERE batch_id IN (SELECT batch_id FROM flat)
UNION ALL SELECT 'windfor', min((publish_time AT TIME ZONE 'Europe/London')::date),
                            max((publish_time AT TIME ZONE 'Europe/London')::date)
FROM bronze.elexon_windfor WHERE batch_id IN (SELECT batch_id FROM flat)
UNION ALL SELECT 'freq', min((measurement_time AT TIME ZONE 'Europe/London')::date),
                         max((measurement_time AT TIME ZONE 'Europe/London')::date)
FROM bronze.elexon_freq WHERE batch_id IN (SELECT batch_id FROM flat)
UNION ALL SELECT 'carbon_regional', min((period_start AT TIME ZONE 'Europe/London')::date),
                                    max((period_start AT TIME ZONE 'Europe/London')::date)
FROM bronze.carbon_regional WHERE batch_id IN (SELECT batch_id FROM flat);
```

**Write down the merge time (UTC).** Azure point-in-time restore is the last
resort for undoing the change, and the server keeps 7 days of history.

### A large bronze

If query 4 adds up to more than 1,500,000 rows, V004 stops with
`bronze is large; disable the Pipeline workflow and run the migration from
your computer`. Do exactly that: disable the workflow (Actions → Pipeline →
Disable), make sure no run is in progress, load your settings as above, and:

```powershell
$env:PGOPTIONS = '-c gridpipe.v004_confirm=yes'
uv run gridpipe --env-file .env.pipeline migrate
Remove-Item Env:PGOPTIONS
```

(V004's own error message names `.env.azure`. A migration file that was applied
cannot change, so the message stays. Use `.env.pipeline`. If the switch is not
done yet, that file does not exist: run the switch first.)

Then enable the workflow again. Expect about twice the disk use afterwards;
`VACUUM FULL` on the five bronze tables gives it back if the disk gets tight
(it locks them while it runs, so do it with the workflow disabled).

### After merging (each step needs the owner's yes)

Not while a pipeline run is in progress: check the Actions tab first.

- **(a) Only if query 5 returned rows.**
  1. If any row has `path_shows_fetch_time = true`, run once from your
     computer: `uv run dbt build --full-refresh --select path:models/silver+`.
     That rebuilds silver and gold.
  2. If any row has `false`, run the Pipeline workflow by hand with
     `backfill_start` and `backfill_end` set to the days from query 6. Those
     replays got their load time as `fetched_at`, so only a fresh fetch
     replaces them.
- **(b) Recommended.** One manual run of the Pipeline workflow with
  `backfill_start` = `SELECT min(settlement_date) FROM bronze.elexon_fuelhh`.
  It fetches every day again, adds only values that changed, and rebuilds gold
  in full.

## Undo the fetch-time change

Only if the change that added `fetched_at` (migration V004) has to be rolled
back. A code revert alone is not enough: the old code does not write
`fetched_at`, which cannot be empty, so every load would fail. If the
quarantine change (V005) is applied, undo that first
([Undo the quarantine change (V005)](#undo-the-quarantine-change-v005)):
`undo_v004.sql` refuses while a newer migration is applied. In this order:

1. Make sure no pipeline run is in progress, or disable the workflow
   (Actions → Pipeline → Disable).
2. Load the settings from `.env.pipeline` (see above) and check where you are
   connected. It must be the Azure server, not a local database:
   `psql -c "select current_database(), inet_server_addr()"`.
3. `psql -v ON_ERROR_STOP=1 -f scripts/undo_v004.sql`. The script is one
   statement, so it completes or changes nothing. It refuses (exit code 3)
   unless V004 is the newest migration. **If the output has an `ERROR` line,
   nothing was changed.** The script also puts the rows right for the old
   code, which reads "newest" as "highest id":
   - For each key it first sets aside the rows whose id is above the row
     fetched last (an old file replayed late has a high id).
   - Then, where the same value is stored more than once (A, B, A), it keeps
     the row with the highest id.
   - Everything set aside is copied to `ops.undo_v004_removed`.
4. Merge the revert of the code change.
5. Enable the workflow again.
6. No backfill is needed to repair the order: after the undo, the highest id
   is the value fetched last. (Do not rely on a backfill for this: the old
   code cannot store a value that is already stored under a lower id.)
7. Last resort: Azure point-in-time restore to before the merge (kept for 7
   days). It creates a new server, so `PGHOST` changes. Data after that point
   comes back with a backfill; the raw responses are also in Blob Storage.

## What the status page headline means

The headline is decided in Python when `status.json` is built (the first rule
that matches wins). Where to look:

| Headline | Go to |
| --- | --- |
| The last run failed. | The lines under it name the failed part and a category. See the table below |
| The last run has not finished. | [The last run has not finished](#the-status-page-says-the-last-run-has-not-finished) |
| No update for N hours. | [No update for N hours](#the-status-page-says-no-update-for-n-hours) |
| Some data has stopped arriving. | [Stale data](#stale-data-check-data-freshness-is-red) |
| Data loaded, but N models could not be built. | [Data test failed](#data-test-failed-build-and-test-the-models-is-red) |
| Data loaded, but N data tests failed. | [Data test failed](#data-test-failed-build-and-test-the-models-is-red) |
| Data loaded, but the data models were not rebuilt after the last run. | See below |
| Running, but some data is late. | [Stale data](#stale-data-check-data-freshness-is-red) (amber is a warning only) |
| Running, with N data test warnings. | [Data test failed](#data-test-failed-build-and-test-the-models-is-red) (warnings do not fail the run) |
| Running, but the dashboard data was not updated. | [Dashboard data was not updated](#the-status-page-says-dashboard-data-was-not-updated) |
| Running normally. The data is up to date. | Nothing |

The line "Dashboard data was not updated (category)" can also appear under any
other headline. It is added at the end and never hides a worse state.

**"The data models were not rebuilt after the last run"** means the newest dbt
results are older than the newest run. After a normal hourly run it should
not appear. It does appear (amber) after a run from your computer
(`gridpipe run --trigger manual`) that was not followed by `dbt build`, until
the next hourly run. The page is right: the data was loaded and not yet tested.

| Category under "The last run failed" | Meaning | Go to |
| --- | --- | --- |
| api_error | The data service did not answer, or answered with an error | [A source failed](#a-source-failed-load-new-data-is-red) |
| bad_response | The service sent data in a shape the pipeline does not understand | [A source failed](#a-source-failed-load-new-data-is-red) (`PayloadError`) |
| storage | The raw response could not be saved to Blob Storage | The run log; check the storage account and the `Storage Blob Data Contributor` role |
| database | The database could not be reached or refused the data | [Database unreachable](#database-unreachable) |
| interrupted | The run was cancelled before it finished | Nothing: the next run starts fresh |
| gap | No new data for 14 days | [A source failed](#a-source-failed-load-new-data-is-red), the 14 days paragraph: run a backfill |
| other | An unexpected error | The run log; `error_message` in `ops.pipeline_runs` has the text |

The page never shows the error text. Read it in the run log or with the query
at the top of this runbook.

## The status page says "The last run has not finished"

The newest run is still marked `running`. Either it is really running (look at
the Actions tab), or it was stopped without writing its end. A run that is
cancelled (Ctrl-C, or SIGTERM, which `gridpipe` turns into the same thing)
ends as `failed` with `interrupted` in its error. This covers `run` and
`backfill`; a `replay` is not covered (it can stay `running` if it is stopped).
Look at the last runs:

```sql
SELECT run_id, status, started_at, finished_at, error_message
FROM ops.pipeline_runs ORDER BY run_id DESC LIMIT 5;
```

If an old row stays `running` after the job has ended, the process was killed
without a chance to write (for example a runner crash). Nothing is lost: the
next run starts fresh. In GitHub Actions a cancel reaches Python only when the
step runs `exec uv run gridpipe ...`; the workflow does that for "Load new
data" and "Backfill past days". A job that is killed hard (a runner crash) can
still leave a `running` row.

## The status page says "Dashboard data was not updated"

The run and the status page are fine, but the files in `site/data/` could not be
built or written. Each deploy replaces the whole site, so until a run succeeds the
site has no data files, only `data/meta.json` with `export_error` set.
The line under the headline names a category. The log of the "Build the status page"
step has the details: the `::warning::` annotation, and `dashboard export failed`
with the traceback.

| Category | Meaning | What to do |
| --- | --- | --- |
| `timeout` | A query took more than 60 s | Check the database size line in the same log. Usually it clears on the next run. If it repeats, run `EXPLAIN (ANALYZE, BUFFERS)` on the query in `src/gridpipe/export.py` (`QUERIES`) |
| `database` | The database refused or lost a query, or a gold column is missing or renamed | If a gold model changed, update `export.py` in the same change. Otherwise see [Database unreachable](#database-unreachable) |
| `io` | The files could not be written to the runner's disk | Rare. Re-run the workflow |
| `other` | A bug (for example a value with no JSON form) | The traceback in the log. Fix `export.py`; the status page needs no change |

A table that does not exist yet is not an error: its file is empty and
`meta.json` lists it with `missing: true` (for example before the first
`dbt build` after a fresh database).

The next hourly run tries again, so nothing needs undoing. To try now: run the
Pipeline workflow by hand, or locally
`uv run gridpipe --env-file .env.pipeline status --out /tmp/site` (read only).

## The dashboard page shows a message instead of charts

`dashboard.html` reads `status.json` and `data/*.json` from the same site. What it says:

| The page says | Meaning | What to do |
| --- | --- | --- |
| "Dashboard data could not be updated." | `meta.json` has `export_error`. The charts are gone until the next good run (no older copy is kept) | See [Dashboard data was not updated](#the-status-page-says-dashboard-data-was-not-updated) |
| "Dashboard data could not be loaded." | `data/meta.json` did not load (the page names the HTTP status, or says it could not be fetched) | Reload. If it repeats, check that the site was deployed and `data/meta.json` exists on it |
| "Dashboard data could not be loaded." and "in a format this page does not know" | `schema_version` of `meta.json` is not the one the page knows: the browser has an older `dashboard.js` than the data (Pages caches up to about 10 minutes) | Reload in a few minutes. If it stays, the page and the export were changed apart |
| "Data is being updated. Reload in a minute." on one chart | That file's `generated_at` differs from `meta.json` after one retry: Pages served two deploys | Wait a minute and reload. Pages can lag about 10 minutes |
| "No data to show yet." | Every data file is empty | The first `dbt build` has not run, or the database was reset. See the pipeline status page |
| "No update for N hours." banner | `meta.generated_at` is over 2 hours old; the charts show the last data they received | See the next section |

A repeating export failure does not fail the run and opens no issue (known limit, see the
README). Look at the headline of the status page, or at the `::warning::` line of "Build the
status page".

The range buttons only change the address (`#d=7`, `#d=30`, `#d=90`); nothing is stored.

## The status page says "No update for N hours"

The page itself noticed that it has not been refreshed. Either every run is
failing before it reaches the database (there will be an open issue), or the
runs stopped altogether:

- **GitHub disabled the schedule.** GitHub turns off scheduled workflows
  after 60 days without repository activity, and emails the owner first.
  Re-enable it on the Actions tab (Pipeline → Enable workflow).
- **The `AZURE_STORAGE_ACCOUNT` variable was deleted**, so the job skips
  itself.

To get an email when runs stop altogether, set the secret
`HEALTHCHECK_URL` to a free check at healthchecks.io (period 1 hour, grace
1 hour). Every successful run pings it, and it emails you when the pings stop.

## Account and money

- **Free trial:** upgrade the Azure subscription to pay-as-you-go within 30
  days of sign-up, or Azure switches it off. Free amounts continue for 12
  months after that.
- **Budget alert:** after upgrading, run the budget command in [AZURE_SETUP.md](AZURE_SETUP.md#budget-alert-after-you-upgrade)
  (amount 5, an email at 50% actual and at 100% forecast: right for the free
  year, when the normal bill is 0). Do not use `deploy.ps1` for this: it makes a new admin password.
- **Month 11:** decide whether to keep it running (billed from month 13) or
  run `infra/teardown.ps1`.
- **Month 13:** change the budget, or it emails every month
  ([Month 13 budget](#month-13-budget)).

## Switch to the pipeline login

Do this when #12, #13, #14, #15, #17, #18, #19 and #20 are merged to master
and one automatic hourly run after that merge is green (scheduled, or started
by the Cloudflare fallback in #16). Not before: until then master's old `deploy.ps1` and
docs are live, and one run of that old script would quietly put the admin
password back into GitHub. (The owner decided this order on 15 Dec 2026.)

What it does: GitHub's `PGUSER` and `PGPASSWORD` stop being the admin's. They
become `gridpipe`, a login that owns the project schemas and can do nothing
else (no roles, no databases, no admin role). The admin password then never
leaves your computer. The names (server, user, database) stay public
variables on purpose; only the passwords are secret.

About 20 minutes. Check first:

- The last automatic hourly run is green. If not, you cannot tell a login fault from
  an old fault.
- No backfill or hand-run migration is pending, and nothing was merged to
  master in the last hour (so a red run points at one change).
- Your IP can reach the database (the `deployer` firewall rule; see "Database
  unreachable"). Nothing else reads the database (a run is not in progress).

Use a **new window** (no env file loaded into it; see "Use only one file per
window" above). From a checkout of master:

1. `git checkout master`, `git pull`, `uv sync`.
2. Disable the workflow, then check that no run is unfinished (queued and
   waiting runs count, not only running ones). The second command must print `0`:
   ```powershell
   gh workflow disable pipeline.yml --repo skeptre/gb-grid-pipeline
   gh run list --workflow pipeline.yml --repo skeptre/gb-grid-pipeline --json status --jq '[.[] | select(.status != "completed")] | length'
   ```
   If it prints more than 0, wait (or cancel the run) and ask again.
3. Read-only look: `uv run gridpipe --env-file .env.azure setup-pipeline-login --check`.
4. **Rehearsal (required):** `uv run gridpipe --env-file .env.azure setup-pipeline-login --rehearse`.
   It does the whole change, tests it as the login, and rolls it back. It must
   end with `rehearsal OK, rolled back`. Send the report it prints (it has no
   secrets) to Claude. On any refusal or error: stop, enable the workflow
   (`gh workflow enable pipeline.yml --repo skeptre/gb-grid-pipeline`), report.
5. Switch: `uv run gridpipe --env-file .env.azure setup-pipeline-login`.
   It is one transaction: if it fails, nothing changed. It writes
   `.env.pipeline` (the password is never printed). If the file could not be
   written the output says so: use `--rotate` (see "Rotate the pipeline password").
6. `uv run gridpipe --env-file .env.pipeline set-github-login --to pipeline`.
   It checks the sign-in, prints `GitHub PGUSER will be: gridpipe`, refuses
   unless the workflow is disabled, sets the variable and the secret, and reads
   the variable back, and turns the run-time guard on (see below). If it stops
   half way, run it again.
7. Enable the workflow and run it once by hand:
   ```powershell
   gh workflow enable pipeline.yml --repo skeptre/gb-grid-pipeline
   gh workflow run pipeline.yml --repo skeptre/gb-grid-pipeline
   ```
   It must be green, and so must the next automatic hourly run. Then
   `uv run gridpipe --env-file .env.azure setup-pipeline-login --check` must exit 0 (no drift).
8. From now on, every command that writes uses `.env.pipeline`.
9. **On the day of the switch, after the first green automatic hourly run**, re-run
   `.\infra\deploy.ps1` from master (with #19 merged). Until then the admin
   password that GitHub used to hold is still valid (GitHub keeps no history of
   a secret, but anyone who saw it, or a log or copy of it, still has it). The
   re-run gives the admin a new password, written only to `.env.azure`. Check that it does not stop at the guard, that
   `.env.azure` has a new admin password, and that the next run is green.
   (Nothing about the pipeline's login changes.)
10. At month 12: [Month 13 budget](#month-13-budget).

### The run-time guard

After the switch, `COMMENT ON SCHEMA ops` holds `gridpipe-login=<name>`. Every
`migrate`, `run`, `backfill`, `replay`, `status` and `record-dbt-results` first reads it. A run that signs in as
anyone else (for example the admin, because a GitHub secret was put back by
hand), or as a role that can create roles, stops at once with exit code 2 and a
message. Before the switch there is no marker and nothing changes. The setup
and `set-github-login --to pipeline` write it; `set-github-login --to admin` and
`setup-pipeline-login --undo` remove it. `status` and `record-dbt-results` read
it too.

A repair (the setup without flags) turns the guard on. So if GitHub still holds
the admin when you repair, runs will be refused: run `set-github-login --to
admin` or `--to pipeline` to make GitHub and the guard agree.

The guard catches mistakes, not an attacker who holds the pipeline login: the
login owns `ops`, so it can clear the comment. Against a leak, rotate the
password.

If the guard stops a run you want, do not edit the comment by hand. Go back on
purpose ("Go back to the admin login"), or fix the secret (`set-github-login --to
pipeline`).

### Notes

- `setup-pipeline-login` writes `.env.pipeline` next to the `--env-file` you give
  it (change with `--out`). Keep both files out of folders that others can read.
- On Windows the file permission `0600` does nothing. Keep the checkout in a
  folder that only you can read (your user folder), and do not put it in a
  shared or synced folder.
- The switch also tries `REVOKE CREATE ON SCHEMA public FROM PUBLIC`, so the
  login cannot leave objects there. If the admin is not the owner of `public`
  it only warns: close it as the owner.
- `--check` also lists what the login owns outside the project schemas. That is
  drift (exit 3): the pipeline never creates such things. `--undo` refuses while
  they exist, because it would hand them to the admin.

## A run fails with "permission denied for ..." or "must be owner of ..."

Always the first step: the login does not own something the admin made (an
`.env.azure` command, a hand-run script). Nothing is undone by the fix.

1. Disable the workflow and check that no run is unfinished (as in step 2 above).
2. `uv run gridpipe --env-file .env.azure setup-pipeline-login --check` lists
   the objects the login does not own (and every schema with its owner).
3. `uv run gridpipe --env-file .env.azure setup-pipeline-login` (no flags) hands
   them to the login. The login's password stays the same, and no file is written.
4. Enable the workflow, run it once. If you used `.env.azure` by mistake for a
   command that writes, this is the same repair.

## Rotate the pipeline password

Needed if `.env.pipeline` is lost, or the password may have leaked. Breaks the
runs until GitHub has the new one, so disable the workflow first.

1. Disable the workflow, and check that no run is unfinished.
2. `uv run gridpipe --env-file .env.azure setup-pipeline-login --rotate`
   (new `.env.pipeline`; the old password stops working). It first blocks the
   login, ends all of its open sessions, sets the new password, allows the login
   again, and ends its sessions once more after the change is saved (a session
   opened during the change would otherwise have used the old password). A
   session that signs in with the old password after that fails.
3. `uv run gridpipe --env-file .env.pipeline set-github-login --to pipeline`.
4. Enable the workflow and run it once.

## Go back to the admin login

The admin password does not change, so this needs no database change apart from
the guard comment. The admin keeps working on the objects the login owns, and the run-time guard is turned
off.

**Not if the pipeline password may have leaked: rotate instead** ("Rotate the
pipeline password"). Never fall back to the admin after a leak: admin work on
tables the login owns runs the login's triggers and functions with the admin's
rights (ADR 0009).

1. Disable the workflow.
2. `uv run gridpipe --env-file .env.azure set-github-login --to admin`
   (it prints `GitHub PGUSER will be: gridadmin`, and turns the guard off).
3. Enable the workflow and run it once.

## Remove the pipeline login

Only after the admin is back in GitHub
(`uv run gridpipe --env-file .env.azure set-github-login --to admin`, see
"Go back to the admin login"), with the workflow disabled. The command refuses
while GitHub's `PGUSER` is still the login (and, if `gh` cannot be asked,
unless you add `--force`).

`uv run gridpipe --env-file .env.azure setup-pipeline-login --undo`

Everything the login owned goes back to the admin and the login is dropped.

## Month 13 budget

Your Azure free account started on 13 Dec 2026, so month 13 begins around
13 Dec 2027 (check the date on the subscription's page). From then the server
is billed, and the free-year budget (amount 5, email at 50%) would send an email
every month. The rule: every alert line (amount x threshold) must sit above the
normal monthly bill, so only an unusual month sends an email.

Before month 13 starts, change it (the expected bill is about 14 in your
currency; that is an estimate, plus or minus 1):

```powershell
az deployment group create -g rg-gb-grid -n gb-grid-budget -f infra/budget.bicep -p budgetContactEmail=<email> budgetAmount=16 actualThreshold=100
```

Alerts then sit at 16 (actual) and 16 (forecast). After the first paid month,
set the amount from its real bill (about 1.2 times the bill) and run the same
command again with that `budgetAmount`.

`deploy.ps1 -BudgetEmail` would reset the budget to amount 5 and 50% (its
defaults), so do not use it after month 12 without those parameters. If Azure
refuses the redeploy because of the start date, pass the original one:
`budgetStartDate=<date>` from `az consumption budget show --budget-name gb-grid-monthly-budget -g rg-gb-grid`.

## Test the alerting

Actions → Pipeline → Run workflow → tick `force_failure`. The run is
recorded as failed, an issue opens, and the next normal run closes it.

To test a cancel: start a normal run, and press "Cancel workflow" while "Load
new data" is running. Check three things:

1. The "Sign in to Azure again" and "Close the database firewall" steps still
   run (cancelling does not skip them).
2. The failure issue opens or gets a comment.
3. `ops.pipeline_runs` shows that run as `failed` with `interrupted` in its
   error. If it stays `running`, the signal did not reach Python.

Close the issue by hand afterwards if you do not want to wait for the next
good run.

## Before and after merging the quarantine change (V005)

Migration V005 changes `ops.quarantine` so that each bad record is stored once
(with `seen_count`, `quarantined_at` as first seen and `last_seen_at`). It
merges the repeated rows that are already there. It touches no bronze table.

**Before merging (read-only).** How big is the table?

```sql
SELECT count(*) AS rows, count(DISTINCT (source, reason, record)) AS records,
       pg_size_pretty(pg_total_relation_size('ops.quarantine')) AS size
FROM ops.quarantine;
```

**Time.** One table rewrite, one grouping, one delete and one index, on this
table only, with the table locked until the end. If the lock cannot be had
within 30 seconds the migration fails cleanly and the next hourly run tries
again. The local times were measured on a Linux machine with PostgreSQL 16, on synthetic rows
(one bad fuel type, every record repeated); the Azure times are an estimate of
3 to 10 times slower, not measured:

| Rows (different records) | Local machine (measured) | On the Azure B1ms server (estimate) |
| --- | --- | --- |
| 240,000 (1,400): about one month of one always-bad fuel type | 1.9 s | 6-20 s |
| 2,900,000 (17,500): about one year of the same | 71 s | 4-12 min |

The table is about 35% larger afterwards, until a `VACUUM FULL` (the merged
rows stay as dead space; `VACUUM FULL ops.quarantine` gives it back and locks
the table while it runs, so do that with the workflow disabled). While V005
runs, the peak disk use is about 2.4 times the table's size, plus the
write-ahead log.

Both fit the 45-minute job limit. A normal table (a few bad records, each
repeated about 190 times in 8 days) is far smaller and takes about 2 seconds.

**Above 1,000,000 rows,** run it by hand with the workflow disabled, so a job
timeout cannot stop it half way (it would roll back, and nothing would be lost,
but the hourly job would fail each hour):

1. Actions → Pipeline → Disable workflow. Make sure no run is in progress.
2. Load the settings from `.env.pipeline` (see "Before and after merging the
   fetch-time change") and check the server:
   `psql -c "select current_database(), inet_server_addr()"`.
3. `uv run gridpipe --env-file .env.pipeline migrate`. It prints `applied: [5]`.
4. Enable the workflow again.

Expect the peak disk use to be about 2.4 times the table's size, plus the write-ahead log.

**Order of work.** In production the migration is the "Apply database
migrations" step of the hourly job, which runs before loading, and the workflow
lets only one job run at a time, so nothing overlaps. Something outside the
workflow (a backfill or replay from your computer) could. So: no run from your
computer against Azure in the hour of the merge, and update your local checkout
first. Old code on the new table fails its batch on the first repeated bad
record (the batch rolls back and the raw file is kept).

**After merging.** The next hourly run prints `applied: [5]`. Check:

```sql
SELECT count(*), sum(seen_count) FROM ops.quarantine;
```

## Undo the quarantine change (V005)

Only if V005 has to be rolled back. A code revert alone is not enough: the old
code inserts a row every time, and V005's unique key refuses the second copy of
a bad record, so every batch with a repeated bad record would fail. In this order:

1. Disable the workflow (Actions → Pipeline → Disable) and make sure no run is
   in progress.
2. Load the settings from `.env.pipeline` and check that you are on the Azure
   server: `psql -c "select current_database(), inet_server_addr()"`.
3. `psql -v ON_ERROR_STOP=1 -f scripts/undo_v005.sql`. The script is one
   statement, so it completes or changes nothing. It refuses unless V005 is the
   newest migration. **If the output has an `ERROR` line, nothing was changed.**
4. Merge the revert of the code change.
5. Enable the workflow again.

Not restored: the duplicate rows V005 merged, and their counts. The old code
works on the merged table. To undo V004 as well, undo V005 first.

Also run this once, after the code revert is merged: the old code does not
write dbt model rows and its pass-rate query counts every stored row, so the
model rows V005's release stored would skew the pass rate.

```sql
DELETE FROM ops.dbt_test_results WHERE resource_type NOT IN ('test', 'unit_test');
```

## Database size

The status page and the "Build the status page" step of every run show the
database size and the five largest tables, for example
`database 1.2 GB; largest: bronze.elexon_freq 812.4 MB, ...`.

The server's disk is 32 GiB and does not grow by itself. Microsoft's rule
([storage concepts](https://learn.microsoft.com/azure/postgresql/compute-storage/concepts-storage)):
"The server automatically switches to read-only mode when the storage usage
reaches 95 percent, or when the available capacity is less than 5 GiB."
Read-only means every run fails. On a 32 GiB disk that happens at about 27 GiB
used. Storage holds the database files, temporary files, transaction logs and
server logs, and it can only be scaled up, never down.

The number on the page is this database only, so it is lower than what Azure
counts. To watch the real figure, use the Azure metric "Storage percent" (or
"storage used") of the server in the portal. Nothing here prunes data
automatically.

- Plan a clean-up at about 20 GB used (for example archive and delete old
  `bronze.elexon_freq` rows, the largest table). A clean-up needs the owner's
  decision.
- Raising the disk size in the Azure portal is possible but cannot be undone.
