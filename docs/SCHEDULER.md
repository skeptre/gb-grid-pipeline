# Schedule fallback (Cloudflare Worker)

## What it does

A small Cloudflare Worker wakes up at minute 53 of every hour (UTC).
It asks GitHub: "Did the pipeline workflow start this hour?"

- If yes (any run, any trigger, any status), it does nothing.
- If no, it starts the workflow (`workflow_dispatch` on `master`).
- If GitHub does not answer the question, it starts the workflow anyway.

A duplicate run is harmless. Runs queue one at a time (`concurrency: pipeline`) and loads skip rows they already have. A missed hour is the real problem.

The code is in `scheduler/`. It has no dependencies.

## Why it is needed

GitHub's `schedule` trigger is best effort. This workflow's whole history has two runs from the schedule:
13 Dec 21:41 and 15 Dec 03:41. About 22 hourly slots were skipped. Another GitHub workflow would use the same scheduler, so it would skip too. An outside clock does not.

## One-time setup

You need a Cloudflare account (the free plan is enough) and Node 22.

### 1. Create a GitHub token

GitHub, Settings, Developer settings, Personal access tokens, Fine-grained tokens, Generate new token.

- Resource owner: `skeptre`
- Expiration: 1 year (put a reminder in your calendar for 2 weeks before)
- Repository access: Only select repositories, then `gb-grid-pipeline`
- Permissions, Repository: **Actions: Read and write**. (Metadata: Read-only is added by itself.)

Copy the token once. Do not put it in a file or in Git.

### 2. Deploy the Worker

```bash
cd scheduler
npx wrangler login
npx wrangler deploy
npx wrangler secret put GITHUB_TOKEN     # paste the token when asked
```

The first deploy creates the Worker without a token. Any tick before you add the secret fails with a clear error. That is safe.

### 3. Test one tick

```bash
cd scheduler
npx wrangler dev --test-scheduled
curl "http://localhost:8787/__scheduled"
```

Status: **unverified**. Cloudflare's current docs
(<https://developers.cloudflare.com/workers/configuration/cron-triggers/>)
describe this instead, and I could not run it here:

```bash
npx wrangler dev
curl "http://localhost:8787/cdn-cgi/local/scheduled"
```

Use the second form first. Wrangler needs the token locally: put `GITHUB_TOKEN=...` in `scheduler/.dev.vars` (this file is for your machine only; do not commit it).
Warning: a local test calls the real GitHub API. If no run exists this hour, it **starts a real workflow run**.

### 4. Watch the first real hour

1. Open Cloudflare dashboard, Workers & Pages, `gb-grid-scheduler`, Logs. Wait for minute 53.
2. You should see one line: `skip: N run(s) since HH:00Z` or `dispatched`.
3. In GitHub, Actions, *Pipeline*: if it said `dispatched`, a run with trigger "workflow_dispatch" should appear within seconds.
4. Check three hours in a row.

Log lines you may see:

| Line | Meaning |
| --- | --- |
| `skip: N run(s) since HH:00Z` | GitHub already started a run this hour. Nothing to do. |
| `dispatched` | No run this hour. The Worker started one. |
| `get-failed-dispatched` | The check failed, so it started one anyway. A `warn:` line says why. |
| error `dispatch failed: HTTP 401` | Token is wrong or expired. Rotate it. |
| error `dispatch failed: HTTP 404` | Token cannot see the repo, or the workflow file name is wrong. |
| error `dispatch failed: HTTP 422` | The `GIT_REF` branch or the workflow's `workflow_dispatch` trigger is missing. |

The Worker never writes the token to logs.

## Rotate the token

1. Make a new token (step 1).
2. `cd scheduler && npx wrangler secret put GITHUB_TOKEN` and paste it.
3. Delete the old token in GitHub.

Do this before the expiry date. healthchecks.io will email you if runs stop, but only after a gap.

## Turn it off

Either:

- Cloudflare dashboard, Workers & Pages, `gb-grid-scheduler`, Settings, Triggers, delete the cron trigger; or
- `cd scheduler && npx wrangler delete`.

Then delete the GitHub token.

## Settings

In `scheduler/wrangler.toml`: `GITHUB_REPO`, `WORKFLOW_FILE`, `GIT_REF` and the cron `53 * * * *`.
Cloudflare cron triggers always use UTC.

## Cloudflare free-plan limits

From <https://developers.cloudflare.com/workers/platform/limits/>
(read through a summarising fetch tool on 14 Dec 2026, so treat the numbers as **unverified** until you check the page):

- 5 cron triggers per account. This Worker uses 1.
- 10 ms CPU time per cron invocation. Waiting for GitHub does not count as CPU time. The code does almost no work.
- 50 subrequests per invocation. This Worker makes at most 2.
- 100,000 requests per day. This Worker makes 24 invocations a day.
- Workers Logs are kept up to 7 days (<https://developers.cloudflare.com/workers/observability/logs/workers-logs/>).
  The page did not list free-plan allowances. Unverified.

## Tests

```bash
cd scheduler
node --test
```

CI does not run these tests yet. Adding a job is a follow-up, because `.github/` was not changed on this branch.
