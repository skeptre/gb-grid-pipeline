# Azure setup

How to create everything the pipeline needs in Azure. About 15 minutes, most
of it waiting for Azure. You run one script; it asks before creating anything.

```mermaid
flowchart TD
    A["1. Install the Azure CLI and GitHub CLI"] --> B["2. az login + gh auth login"]
    B --> C["3. Pre-flight checks<br/>(creates nothing)"]
    C --> D["4. .\infra\deploy.ps1"]
    D --> E["5. Merge to master,<br/>run the workflow once"]
    E --> F["Hourly at minute 17"]

    D -.creates.-> R1["Resource group<br/>rg-gb-grid"]
    D -.creates.-> R2["Storage account<br/>container: raw"]
    D -.creates.-> R3["PostgreSQL 16 Flexible Server<br/>B1ms, database gb_grid"]
    D -.creates.-> R4["Entra app<br/>gh-gb-grid-pipeline"]
    D -.sets.-> R5["GitHub secrets<br/>and variables"]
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
| Password | 32 random characters, made on your machine | Never printed, never committed |
| Bicep deploy | Storage account, container `raw`, PostgreSQL 16 server, database `gb_grid`, a firewall rule for your IP, roles | Defined in `infra/main.bicep`, so the whole setup can be rebuilt |
| `.env.azure` | Connection details for your machine (git-ignored) | Lets you run the pipeline or `psql` locally against Azure |
| GitHub | 4 secrets and 6 variables on the repository | What the hourly workflow reads |

### Running the script again

Do not run it again just to be safe. Each run:

- makes a **new database password** and sets it on the server;
- sets the `PGPASSWORD` secret and the `PGUSER` and `PGHOST` variables again,
  but only if `gh` is installed and signed in. If not, the script only
  prints the values. The new password is already on the server, so every
  hourly run fails until you copy `PGPASSWORD` into the GitHub secret by
  hand. Read the end of the script's output to check which case you got;
- rewrites `.env.azure` with the new password;
- makes a run that is in progress fail, because its password stops working.

Run it again only to repair something (a lost role, the federated
credential, a renamed repo), and only when no workflow run is in progress.
Check the Actions tab first. Old copies of `.env.azure` stop working.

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

- **Secrets:** `AZURE_CLIENT_ID`, `AZURE_TENANT_ID`, `AZURE_SUBSCRIPTION_ID`, `PGPASSWORD`
- **Variables:** `AZURE_RESOURCE_GROUP`, `AZURE_POSTGRES_SERVER`, `AZURE_STORAGE_ACCOUNT`, `PGHOST`, `PGUSER`, `PGDATABASE`

If `gh` is not signed in, the script prints these so you can add them at
`https://github.com/skeptre/gb-grid-pipeline/settings/secrets/actions`.

## 5. First run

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
  month 11 and run the teardown script, or accept the cost.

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
| Local connection refused | Your public IP changed | Update the `deployer` rule: `az postgres flexible-server firewall-rule update -g rg-gb-grid -s <server> -n deployer --start-ip-address <ip> --end-ip-address <ip>`, or edit it in the portal (server → Networking). `<server>` is the first part of `PGHOST` in `.env.azure`. `<ip>` is your public IP, for example from `curl https://api.ipify.org`. If the `deployer` rule does not exist, use `create` with the same flags. Do not run `deploy.ps1` for this |

## Teardown

```powershell
.\infra\teardown.ps1
```

Deletes the resource group and the Entra app after you type the resource
group name. Then delete the `AZURE_STORAGE_ACCOUNT` repository variable so
the hourly workflow skips itself.
