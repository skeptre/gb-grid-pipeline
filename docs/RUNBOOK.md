# Runbook

What to do when the pipeline raises an alert. Each section: what you see,
what it means, what to do.

```mermaid
flowchart TD
    A["Issue: Pipeline failing since ..."] --> B["Open the run log<br/>(link in the issue)"]
    B --> C{"Which step is red?"}
    C -->|"Sign in / firewall /<br/>Wait for the database"| D["Azure side:<br/>see 'Database unreachable'"]
    C -->|"Load new data"| E["An API or a parser:<br/>see 'A source failed'"]
    C -->|"Build and test<br/>the models"| F["A data test failed:<br/>see 'Data test failed'"]
    C -->|"Check data freshness"| G["No new rows for hours:<br/>see 'Stale data'"]
```

The alert is one GitHub issue with the label `pipeline-failure`, assigned
to the repository owner. Later failures add comments to it. The next
successful normal run closes it (a backfill does not), so a closed issue
means a later run worked. After
"no new data for 14 days", a backfill may still be needed.

Useful queries (connect with the settings in `.env.azure`):

```sql
-- The last runs
SELECT run_id, started_at, trigger, status, rows_inserted, error_message
FROM ops.pipeline_runs ORDER BY started_at DESC LIMIT 10;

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

**It means:** the data broke a rule. Every failing test saves its rows in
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

**Do:** check the source's newest period on the status page and in the API.
If the API really has nothing new, wait. If it does, look for rows in
quarantine (below).

## Quarantine is filling up

**You see:** the status page shows records set aside in the last 24 hours.

```sql
SELECT reason, count(*), min(quarantined_at), max(quarantined_at)
FROM ops.quarantine GROUP BY reason ORDER BY count(*) DESC;
```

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
uv run gridpipe --env-file .env.azure replay --source fuelhh .\raw-copy\fuelhh\2026\12\09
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

## Before and after merging the fetch-time change (PR 1b)

This change adds a column to every bronze row (migration V004). It is the one
change here that cannot simply be reverted, and its cost grows with the data.

**When.** Merge it within about 4 weeks of the hourly schedule starting. V004
rewrites every bronze row once, with a lock on all five bronze tables, and
needs about twice the disk until a VACUUM. Locally that is under a second
now, about 14 seconds after a month of data and about 5 minutes after a year.
On the small Azure server it can pass the 30-minute job timeout somewhere
between 3 and 8 months. So above 1,500,000 bronze rows the migration refuses to
run on its own (see "A large bronze" below).

**Settings in your shell without the password on a command line.** In
PowerShell, from the repository folder, read the file into the session:

```powershell
Get-Content .env.azure | Where-Object { $_ -match '^\s*[^#\s][^=]*=' } | ForEach-Object {
    $name, $value = $_ -split '=', 2
    Set-Item -Path "Env:$($name.Trim())" -Value $value.Trim()
}
```

`psql` and `gridpipe` then read `PGHOST`, `PGUSER`, `PGPASSWORD` and the rest
from the session. Close the window afterwards. Do not type the password into
a command.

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
uv run gridpipe --env-file .env.azure migrate
Remove-Item Env:PGOPTIONS
```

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
`fetched_at`, which cannot be empty, so every load would fail. In this order:

1. Make sure no pipeline run is in progress, or disable the workflow
   (Actions → Pipeline → Disable).
2. Load the settings from `.env.azure` (see above) and check where you are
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
- **Budget alert:** after upgrading, run the budget command in [AZURE_SETUP.md](AZURE_SETUP.md#budget-alert-after-you-upgrade). Do not use `deploy.ps1` for this: it makes a new database password.
- **Month 11:** decide whether to keep it running (billed from month 13) or
  run `infra/teardown.ps1`.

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
