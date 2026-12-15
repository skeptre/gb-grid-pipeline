# Schedule fallback (Cloudflare Worker)

## What it does

A small Cloudflare Worker wakes up at minute 53 of every hour (UTC).
It asks GitHub: "Did the pipeline workflow start this hour?"

- If yes (any run, any trigger, any status), it does nothing.
- If no, it starts the workflow (`workflow_dispatch` on `master`).
- If GitHub does not answer the question, it starts the workflow anyway.
- If starting the workflow fails with a network error or a 5xx answer, it waits about 5 seconds and tries once more.

A duplicate run of a normal hourly run is harmless. Loads skip rows they already have.

The workflow has `concurrency: pipeline`. That group keeps at most one run waiting.
A newer run replaces a run that is still waiting. So do not queue two backfills back to back: the second one can cancel the first one's waiting slot, or be cancelled by a later run.
A missed hour is the real problem. This Worker fixes that.

The code is in `scheduler/`. It has no dependencies.

## Why it is needed

GitHub's `schedule` trigger is best effort. This workflow has only 3 runs in its whole history:

- schedule, 13 Dec 21:41
- manual dispatch, 13 Dec 22:25
- schedule, 15 Dec 03:41

That is about 29 or more hourly slots missed. Another GitHub workflow would use the same scheduler, so it would skip too. An outside clock does not.

## One-time setup

You need a Cloudflare account (the free plan is enough) and Node 22.19 or newer (the latest wrangler needs it).

### 1. Create a GitHub token

1. Open this pre-filled link (it sets the name, owner, 1-year expiry and Actions: Read and write):
   <https://github.com/settings/personal-access-tokens/new?name=gb-grid-scheduler&target_name=skeptre&expires_in=366&actions=write>
2. Check the **Token name** field says `gb-grid-scheduler`.
3. Resource owner: `skeptre`.
4. Repository access: **Only select repositories**, then `gb-grid-pipeline`. (There is no link parameter for this. You must click it.)
5. Permissions, Repository: **Actions: Read and write**. Metadata: Read-only is added by itself. Add nothing else.
6. Expiration: 1 year. Put a reminder in your calendar for 2 weeks before.
7. Generate the token and copy it once.

Only paste the token into `wrangler secret put` (below) and, for a local test, into `scheduler/.dev.vars`. Never commit it. Delete `.dev.vars` after the test.

### 2. Deploy the Worker

```bash
cd scheduler
npx wrangler login
npx wrangler deploy
npx wrangler secret put GITHUB_TOKEN     # paste the token when asked
```

The first deploy creates the Worker without a token. Any tick before you add the secret fails with a clear error. That is safe.

Cron changes can take up to 15 minutes to reach Cloudflare. Wait for a :53 that is at least 15 minutes after the deploy before you judge it.

### 3. Test one tick on your computer

Warning: a local test calls the real GitHub API. If no run exists this hour, it **starts a real workflow run**.

1. Create `scheduler/.dev.vars` with one line: `GITHUB_TOKEN=<your token>`
2. Terminal 1:
   ```bash
   cd scheduler
   npx wrangler dev
   ```
   It prints a local address, usually `http://localhost:8787`.
3. Terminal 2 (use the address from terminal 1):
   ```bash
   curl "http://localhost:8787/cdn-cgi/local/scheduled"
   ```
4. Success: terminal 1 shows a `skip:` or `dispatched` line.
   If the tick throws (for example HTTP 401), curl gets `exception` with HTTP status 500, and terminal 1 shows the error.
5. Stop `wrangler dev` (Ctrl+C) and **delete `scheduler/.dev.vars`**.

Source: <https://developers.cloudflare.com/workers/configuration/cron-triggers/>. This command was checked by the reviewer with wrangler 4.173.1.

### 4. Watch the first real hour

1. Open Cloudflare dashboard, Workers & Pages, `gb-grid-scheduler`, Logs. Wait for minute 53 (see the 15-minute note above).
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
| error `dispatch failed … workflow disabled` | GitHub disabled the workflow. Actions, Pipeline, **Enable workflow**. |

The Worker never writes the token to logs.

## Rotate the token

1. Make a new token (step 1).
2. `cd scheduler && npx wrangler secret put GITHUB_TOKEN` and paste it.
3. Delete the old token in GitHub.

Do this before the expiry date. healthchecks.io will email you if runs stop, but only after a gap.

## If the token leaks

What someone could do with it, on `gb-grid-pipeline` only:

- start any `workflow_dispatch` workflow with any inputs (backfills, `force_failure`, record-samples commits);
- cancel, re-run or delete runs and logs;
- disable workflows.

What they cannot do: read secrets, push code, or reach Azure.

Steps:

1. Delete the token in GitHub (Settings, Developer settings, Fine-grained tokens).
2. Make a new one (step 1).
3. `cd scheduler && npx wrangler secret put GITHUB_TOKEN`.
4. Check the Actions tab for runs you did not expect.

## Turn it off

Use this when you pause or tear down the project. Do both parts.

1. Stop the Worker: `cd scheduler && npx wrangler delete`.
   Deleting only the cron trigger in the dashboard works, but the next `wrangler deploy` puts it back.
2. Delete the GitHub token.

## Settings

In `scheduler/wrangler.toml`: `GITHUB_REPO`, `WORKFLOW_FILE`, `GIT_REF` and the cron `53 * * * *`.
Cloudflare cron triggers always use UTC.
`workers_dev = false` means the Worker has no public `*.workers.dev` address. It only runs on its cron trigger.

## Cloudflare free-plan limits

From <https://developers.cloudflare.com/workers/platform/limits/>:

- 5 cron triggers per account. This Worker uses 1.
- 10 ms CPU time per cron trigger. Waiting for GitHub does not count as CPU time. The code does almost no work.
- 15 minutes duration per cron trigger.
- 50 subrequests per invocation. This Worker makes at most 3 (1 check, 2 dispatch tries).
- 100,000 requests per day. This Worker runs 24 times a day.

Workers Logs keep 7 days: <https://developers.cloudflare.com/workers/observability/logs/workers-logs/>

## Tests

```bash
cd scheduler
node --test
```

CI does not run these tests yet. Adding a job is a follow-up, because `.github/` was not changed on this branch.
