# Azure setup

How to create everything the pipeline needs in Azure. About 15 minutes, most
of it waiting for Azure. You run one script; it asks before creating anything.

```mermaid
flowchart TD
    A["1. Install the Azure CLI and GitHub CLI"] --> B["2. az login + gh auth login"]
    B --> C["3. Pre-flight checks<br/>(creates nothing)"]
    C --> D["4. .\infra\deploy.ps1"]
    D --> L["5. setup-pipeline-login,<br/>then set-github-login<br/>(the pipeline's own login)"]
    L --> E["6. Merge to master,<br/>run the workflow once"]
    E --> F["Hourly at minute 17"]

    D -.creates.-> R1["Resource group<br/>rg-gb-grid"]
    D -.creates.-> R2["Storage account<br/>container: raw"]
    D -.creates.-> R3["PostgreSQL 16 Flexible Server<br/>B1ms, database gb_grid"]
    D -.creates.-> R4["Entra app<br/>gh-gb-grid-pipeline"]
    D -.sets.-> R5["GitHub secrets<br/>and variables<br/>(no database login)"]
    L -.sets.-> R6["GitHub PGUSER<br/>and PGPASSWORD"]
```

## 1. Install the tools

```powershell
winget install Microsoft.AzureCLI
winget install GitHub.cli
```

Close and reopen PowerShell afterwards so both are on your PATH.

## 2. Sign in

```powershell
az login
gh auth login
```

If `az account show` lists the wrong subscription, pick the right one with
`az account set --subscription "<name>"`.

## 3. Pre-flight checks (create nothing)

```powershell
az account show --query "{name:name, id:id, state:state}" -o table
az provider register --namespace Microsoft.DBforPostgreSQL --wait
az provider register --namespace Microsoft.Storage --wait
foreach ($r in 'uksouth','ukwest','northeurope','swedencentral') {
    $out = az postgres flexible-server list-skus --location $r -o tsv 2>$null
    if ($LASTEXITCODE -eq 0 -and $out) { "$r : open" } else { "$r : restricted" }
}
az bicep install
```

New subscriptions are often barred from creating PostgreSQL in some regions.
The last check shows which regions are open to you.

## 4. Deploy

From the repository root:

```powershell
.\infra\deploy.ps1
```

If UK South was "restricted", keep storage in UK South and put only the
database elsewhere:

```powershell
.\infra\deploy.ps1 -PostgresLocation ukwest
```

The script shows the subscription and asks before it creates anything. It
then checks the PostgreSQL region again and stops, with nothing created, if
the region is barred.

| Step | What | Why |
| --- | --- | --- |
| Resource group | `rg-gb-grid` in UK South | One box for everything, so teardown is one delete |
| Identity | Entra app `gh-gb-grid-pipeline` with a federated credential for `master` | GitHub Actions signs in with a short-lived token. No client secret exists |
| Admin password | 32 random characters, made on your machine, new on every run | Never printed, never committed. Goes to the server and to `.env.azure` only, never to GitHub |
| Bicep deploy | Storage account, container `raw`, PostgreSQL 16 server, database `gb_grid`, a firewall rule for your IP, roles | Defined in `infra/main.bicep`, so the whole setup can be rebuilt |
| `.env.azure` | Admin connection details for your machine (git-ignored) | For read-only looks and the admin-only commands. After the switch (section 5), anything that writes uses `.env.pipeline`, and the guard refuses the admin login |
| GitHub | 3 secrets and 5 variables on the repository | What the hourly workflow reads. Not the database login (next section) |

### Running the script again

A re-run is safe for the pipeline. It does not touch the pipeline's own
database login (`gridpipe`) that GitHub holds. Each run:

- gives the admin a new password on the server. The admin gets a new password, written only to `.env.azure`.
  It never goes to GitHub, and it is not printed;
- sets the 3 secrets and 5 variables in the table above again (never
  `PGUSER` or `PGPASSWORD`), if `gh` is installed and signed in. If not, it
  only prints them: add them by hand at the address it prints (there is no
  database password among them). Read the end of the output to see which
  case you got;
- makes old copies of `.env.azure` stop working. A run in progress is not
  affected, because the workflow uses the pipeline login.

**When it asks first.** If a server exists, the script looks at GitHub's
`PGUSER`. It goes on without asking only when that is a login other than the
admin. If `PGUSER` is the admin (the switch below was not done, or was rolled
back), or `gh` cannot read it, it prints a warning and asks "Run it anyway?
(y/N)". Say `n` and nothing is changed. The reason: GitHub would keep the old
admin password, and the hourly run would fail. Do the switch first (section
5), or put GitHub back in line with `set-github-login --to admin`
(workflow disabled; see [RUNBOOK](RUNBOOK.md#switch-to-the-pipeline-login)).

**Good reasons to run it:**

- To rotate the admin password after the switch: step 9 of the
  [RUNBOOK switch procedure](RUNBOOK.md#switch-to-the-pipeline-login) says to
  do this once, after the first green automatic hourly run.
- To repair something (a lost role, the federated credential, a renamed repo).

Do not run it just to be safe. Check the Actions tab first: no run in progress.

### Budget alert (after you upgrade)

To add the budget alone, without touching the password, secrets or
variables, run the same two calls the script makes:

```powershell
az provider register --namespace Microsoft.Consumption --wait
az deployment group create --resource-group rg-gb-grid --name gb-grid-budget `
    --template-file infra/budget.bicep `
    --parameters budgetContactEmail=you@example.com budgetAmount=5
```

Adds a monthly budget of 5 (in your subscription's currency). Azure emails
you at 50% actual spend and when the forecast passes 100%. A budget alerts; it
does not stop spending. Free-trial subscriptions often refuse budgets: the
command then fails with an error. Run it again after upgrading.

(The script's `-BudgetEmail` option also does everything the script does,
including the new password.)

### What the pipeline identity may do

| Role | Scope | Allows |
| --- | --- | --- |
| Storage Blob Data Contributor | the storage account | Read and write blobs. Account keys are switched off |
| GB Grid Firewall Operator (custom) | the PostgreSQL server | Add and remove firewall rules. Cannot read the password, resize or delete the server |

### GitHub secrets and variables

- **Secrets:** `AZURE_CLIENT_ID`, `AZURE_TENANT_ID`, `AZURE_SUBSCRIPTION_ID`
- **Variables:** `AZURE_RESOURCE_GROUP`, `AZURE_POSTGRES_SERVER`, `AZURE_STORAGE_ACCOUNT`, `PGHOST`, `PGDATABASE`
- **Set by `gridpipe set-github-login`, not by the script:** the variable `PGUSER` and
  the secret `PGPASSWORD` (the pipeline's own login).

If `gh` is not signed in, the script prints the first two lists so you can add
them at `https://github.com/skeptre/gb-grid-pipeline/settings/secrets/actions`.

## 5. Give the pipeline its own database login

The admin can create roles and databases. The pipeline needs neither, so it
gets a login of its own (`gridpipe`) that owns the project schemas and has no
admin rights. GitHub then holds that login, never the admin's password. Why,
and what it can and cannot do: [decision 0009](decisions/0009-pipeline-has-its-own-database-login.md).

Keep the Pipeline workflow disabled until this is done: with no `PGUSER` and
`PGPASSWORD` in GitHub the hourly run fails (the script prints this too). In a
**new window**, from the repository root:

```powershell
uv run gridpipe --env-file .env.azure setup-pipeline-login --rehearse
uv run gridpipe --env-file .env.azure setup-pipeline-login
uv run gridpipe --env-file .env.pipeline set-github-login --to pipeline
```

1. `--rehearse` does the whole change, tests it as the login and rolls back.
   It must end with `rehearsal OK, rolled back`.
2. The second command makes the login and writes `.env.pipeline` (the
   pipeline's settings; git-ignored; the password is never printed).
3. The third proves the login signs in, then sets the variable `PGUSER` and the
   secret `PGPASSWORD` in GitHub (`gh` must be signed in, and the workflow
   disabled).

Then enable the workflow. From then on, every command that writes to the
database uses `.env.pipeline`; `.env.azure` is for setup, checks and undo. An
existing server with the hourly run already going follows the steps in
[RUNBOOK](RUNBOOK.md#switch-to-the-pipeline-login) instead.

## 6. First run

The hourly workflow (`.github/workflows/pipeline.yml`) only runs from
`master`: a schedule exists only once its file is on the main branch, and
the Azure sign-in trusts `master` only. So merge to master first.
Until the `AZURE_STORAGE_ACCOUNT` variable exists the job skips itself, so
merging before you deploy does not produce failed runs.

Then, on GitHub: **Actions → Pipeline → Run workflow**.

1. **First run, empty fields.** Loads the last 9 days of every source and
   builds the models (9 days is what the data checks look at, so the first
   run can pass on its own). About 5 minutes.
2. **History (backfill).** Run it again, one month at a time. Start the
   next month only after the previous run has finished green. Do not queue
   several at once: GitHub keeps only one waiting run and cancels the older
   one.
   - `backfill_start` = `2026-01-01`, `backfill_end` = `2026-01-31`,
     `sources` = `fuelhh,demand,windfor,carbon_regional`. Then the next month,
     and so on, up to yesterday. Starting on 2026-01-01 covers both 2026
     clock changes.
   - `freq` separately: `sources` = `freq`. Start with 7 days
     (`backfill_start` = 7 days ago), then do up to 30 days ago
     (15-second data is large, so only a month).

   Why months: the workflow signs in to Azure once, and that sign-in lasts
   about an hour (an assumption, not measured). After that, saving raw files
   may fail. Time the first month. If it takes more than about an hour, use
   half-months. For `freq`, start with 7 days to time it, then size the
   rest by that.

   Leave `backfill_end` empty for "up to yesterday". A backfill rebuilds the
   gold tables in full at the end.
3. From then on it runs **every hour at minute 17** by itself.

Each run: sign in to Azure (OIDC) → open the database firewall for the
runner's IP → migrations → load new data → `dbt build` → `dbt source
freshness` → close the firewall.

## Costs and the free account

- The free account gives a USD 200 credit for 30 days. **Upgrade to
  pay-as-you-go within 30 days**, or the subscription is switched off.
- After upgrading, the free amounts continue for 12 months from sign-up:
  750 hours a month of a B1ms PostgreSQL server with 32 GB of storage, and
  5 GB of LRS hot blob storage. This project uses one B1ms server, 32 GB with
  auto-grow off, and about 1.5 GB of blobs a year (estimate). The free amount is 5 GB.
- **After 12 months the same resources are billed.** Set a reminder for
  month 11 and run the teardown script, or accept the cost. If you keep it,
  change the budget alert before month 13
  ([RUNBOOK](RUNBOOK.md#month-13-budget); about 13 Dec 2027 for your account).

## Things to know

- **Schedules pause on quiet repos.** GitHub disables scheduled workflows
  after 60 days without repository activity. GitHub emails you first;
  re-enable the workflow on the Actions tab.
- **Cron runs late.** Scheduled runs can start several minutes after the
  time in the workflow, more at busy times.
- **Stopping the server.** `az postgres flexible-server stop` pauses compute
  billing, but Azure starts a stopped server again after 7 days.

## Troubleshooting

| Symptom | Cause | Fix |
| --- | --- | --- |
| "PostgreSQL is restricted in uksouth" | New subscriptions cannot create PostgreSQL in every region | Run again with `-PostgresLocation ukwest` (or another open region) |
| Deploy fails on a role assignment with "does not exist" | The new identity or custom role has not reached every Azure directory server yet | Wait a minute and run the script again |
| Workflow fails at "Sign in to Azure" with `AADSTS700213: No matching federated identity record found` | The subject GitHub sent is not registered in Azure. GitHub may include the account and repo IDs in it (`repo:skeptre@<id>/gb-grid-pipeline@<id>:...`). Also happens when the run is not from `master` | Run `deploy.ps1` again (read [Running the script again](#running-the-script-again) first): it registers both subject formats. Run the workflow from `master` |
| Workflow fails at "Wait for the database" | The server is stopped, or the firewall rule was not created | Start the server; read the firewall step |
| "Budget not created" warning | Free-trial subscriptions often refuse budgets | Ignore it, or run the budget command in "Budget alert" above after upgrading |
| `deploy.ps1` stops with "A server already exists ..." | GitHub's `PGUSER` is the admin, or `gh` could not read it | If the switch is not done, do it first (section 5). Otherwise check `gh auth status` and answer y |
| A run fails with "permission denied for ..." or "must be owner of ..." | An object was made by the admin, not the pipeline login | [RUNBOOK](RUNBOOK.md#a-run-fails-with-permission-denied-for--or-must-be-owner-of-): run `setup-pipeline-login` without flags |
| Local connection refused | Your public IP changed | Update the `deployer` rule: `az postgres flexible-server firewall-rule update -g rg-gb-grid -s <server> -n deployer --start-ip-address <ip> --end-ip-address <ip>`, or edit it in the portal (server → Networking). `<server>` is the first part of `PGHOST` in `.env.azure`. `<ip>` is your public IP, for example from `curl https://api.ipify.org`. If the `deployer` rule does not exist, use `create` with the same flags. Do not run `deploy.ps1` for this |

## Teardown

```powershell
.\infra\teardown.ps1
```

Deletes the resource group and the Entra app after you type the resource
group name (and removes `.env.azure` and `.env.pipeline`). Then delete the
`AZURE_STORAGE_ACCOUNT` repository variable so the hourly workflow skips itself,
and the `PGPASSWORD` secret, which points at a server that is gone.
