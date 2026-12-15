<#
.SYNOPSIS
    Creates everything the GB grid pipeline needs in Azure and wires it to GitHub.

.DESCRIPTION
    Run this once from the repository root, after `az login`:

        .\infra\deploy.ps1

    It is safe to run again: every step either creates what is missing or
    updates what is there.

    Running it again is safe for the pipeline: the admin gets a new password, written only to .env.azure;
    the pipeline's own login is not touched.
    GitHub holds the pipeline's login (set by `gridpipe set-github-login`),
    never the admin's password. See docs/AZURE_SETUP.md.

    What it does, in order:
      1. Checks you are signed in to Azure and shows the subscription.
      2. Checks that your subscription may create PostgreSQL in the region.
         Nothing is created if it may not.
      3. Creates the resource group (if missing).
      4. Creates the identity GitHub Actions signs in as (an Entra app with a
         federated credential, so no client secret exists anywhere).
      5. Generates a new admin password (never printed, never committed).
      6. Deploys infra/main.bicep: storage, PostgreSQL, roles.
      7. Optional: deploys infra/budget.bicep when you pass -BudgetEmail.
      8. Saves the connection details to .env.azure (git-ignored).
      9. Sets the GitHub secrets and variables, if the gh CLI is signed in.
         Not the database login: that is the owner's own step (see above).

.EXAMPLE
    .\infra\deploy.ps1
    .\infra\deploy.ps1 -PostgresLocation ukwest
    .\infra\deploy.ps1 -BudgetEmail you@example.com

.NOTES
    Nothing here stores a password in the repository. To remove everything
    again, run .\infra\teardown.ps1.
#>
[CmdletBinding()]
param(
    [string]$ResourceGroup = 'rg-gb-grid',
    [string]$Location = 'uksouth',
    [string]$PostgresLocation = '',
    [string]$Repo = 'skeptre/gb-grid-pipeline',
    [string]$Branch = 'master',
    [string]$AppName = 'gh-gb-grid-pipeline',
    [string]$BudgetEmail = '',
    [int]$BudgetAmount = 5,
    [switch]$SkipRegionCheck
)

$ErrorActionPreference = 'Stop'

if (-not $PostgresLocation) { $PostgresLocation = $Location }

function Invoke-Az {
    # Runs an az command and stops the script if it fails. Native commands do
    # not throw in PowerShell, so the exit code has to be checked by hand.
    $output = & az @args
    if ($LASTEXITCODE -ne 0) {
        # Only the first three words (for example "az postgres flexible-server"): the rest
        # can hold a password (--parameters adminPassword=...), and an error text is logged.
        throw "az $($args[0..2] -join ' ') failed (exit code $LASTEXITCODE)"
    }
    return $output
}

function Invoke-AzQuiet {
    # For "does this exist yet?" lookups, where a failure is an answer and not
    # an error. Returns $null on failure. Windows PowerShell 5.1 can turn the
    # hidden error text of a native command into a terminating error, so the
    # preference is relaxed inside this function only.
    $ErrorActionPreference = 'Continue'
    $output = & az @args 2>$null
    if ($LASTEXITCODE -ne 0) { return $null }
    return $output
}

function Test-GhSignedIn {
    if (-not (Get-Command gh -ErrorAction SilentlyContinue)) { return $false }
    $ErrorActionPreference = 'Continue'
    & gh auth status 2>$null | Out-Null
    return ($LASTEXITCODE -eq 0)
}

function Get-GhVariable {
    # The value of a GitHub variable, or $null when it is unknown: gh missing,
    # not signed in, a missing scope, no network, an old gh without
    # `variable get`, no such variable, or an empty value. Every failure is
    # "unknown", and the caller treats unknown as "ask".
    param([string]$Name)
    if (-not (Test-GhSignedIn)) { return $null }
    $ErrorActionPreference = 'Continue'
    $value = & gh variable get $Name --repo $Repo 2>$null
    if ($LASTEXITCODE -ne 0) { return $null }
    $text = ("$value").Trim()
    if (-not $text) { return $null }
    return $text
}

function Get-AdminLoginName {
    # The admin's login: PGUSER in .env.azure, else the Bicep default.
    $file = Join-Path (Split-Path $PSScriptRoot -Parent) '.env.azure'
    if (Test-Path $file) {
        $line = Get-Content $file | Where-Object { $_ -match '^\s*PGUSER\s*=' } | Select-Object -First 1
        if ($line) {
            $name = ($line -split '=', 2)[1].Trim()
            if ($name) { return $name }
        }
    }
    return 'gridadmin'
}

function Test-ReRunNeedsAsking {
    # Fails closed. Go on without asking ONLY when GitHub is known to hold a
    # login that is not the admin. Unknown, or the admin: ask.
    param([string]$GithubUser, [string]$AdminUser)
    if (-not $GithubUser) { return $true }
    return ($GithubUser -eq $AdminUser)
}

function New-DatabasePassword {
    # 32 characters from letters and digits only, so the password never needs
    # escaping. Always has upper, lower and a digit, which Azure requires.
    $upper = 'ABCDEFGHJKLMNPQRSTUVWXYZ'
    $lower = 'abcdefghijkmnopqrstuvwxyz'
    $digit = '23456789'
    $all = $upper + $lower + $digit
    $rng = [System.Security.Cryptography.RandomNumberGenerator]::Create()
    $bytes = New-Object byte[] 32
    $rng.GetBytes($bytes)
    $chars = for ($i = 0; $i -lt 32; $i++) {
        switch ($i) {
            0 { $upper[$bytes[$i] % $upper.Length] }
            1 { $lower[$bytes[$i] % $lower.Length] }
            2 { $digit[$bytes[$i] % $digit.Length] }
            default { $all[$bytes[$i] % $all.Length] }
        }
    }
    return -join $chars
}

# ---------------------------------------------------------------- 1. sign-in

if (-not (Get-Command az -ErrorAction SilentlyContinue)) {
    throw 'The Azure CLI is not installed. Install it with: winget install Microsoft.AzureCLI'
}

$account = Invoke-AzQuiet account show --output json | ConvertFrom-Json
if (-not $account) {
    throw 'Not signed in to Azure. Run "az login" first, then run this script again.'
}

$subscriptionId = $account.id
$tenantId = $account.tenantId
Write-Host "Subscription: $($account.name) ($subscriptionId)" -ForegroundColor Cyan
Write-Host "Storage region: $Location    PostgreSQL region: $PostgresLocation" -ForegroundColor Cyan

$answer = Read-Host 'Create the GB grid resources in this subscription? (y/N)'
if ($answer -notmatch '^[yY]') {
    Write-Host 'Stopped. Nothing was created.'
    exit 0
}

Write-Host 'Registering resource providers (first time only, can take a minute)...' -ForegroundColor Cyan
foreach ($provider in 'Microsoft.Storage', 'Microsoft.DBforPostgreSQL') {
    Invoke-Az provider register --namespace $provider --wait | Out-Null
}

# ------------------------------------------------------- 2. region check

# New subscriptions are often barred from creating PostgreSQL in some regions.
# Check before creating anything, so a refusal leaves nothing half-built.
if (-not $SkipRegionCheck) {
    Write-Host "Checking that PostgreSQL B1ms can be created in $PostgresLocation..." -ForegroundColor Cyan
    $skus = Invoke-AzQuiet postgres flexible-server list-skus --location $PostgresLocation --output json
    $skuText = ($skus | Out-String)
    if (-not $skus -or $skuText -notmatch 'B1ms') {
        Write-Host ''
        Write-Host "PostgreSQL is restricted in $PostgresLocation for this subscription. Nothing was created." -ForegroundColor Red
        Write-Host 'Try another region for the database only, for example:'
        Write-Host '    .\infra\deploy.ps1 -PostgresLocation ukwest'
        Write-Host '    .\infra\deploy.ps1 -PostgresLocation northeurope'
        Write-Host '    .\infra\deploy.ps1 -PostgresLocation swedencentral'
        exit 1
    }
}

# ------------------------------------------------------- 3. resource group

$groupExisted = ((Invoke-Az group exists --name $ResourceGroup) -eq 'true')
if ($groupExisted) {
    Write-Host "Resource group $ResourceGroup already exists." -ForegroundColor Cyan
}
else {
    Write-Host "Creating resource group $ResourceGroup in $Location..." -ForegroundColor Cyan
    Invoke-Az group create --name $ResourceGroup --location $Location --output none
}

# ---------------------------------- 3b. a re-run must not strand the pipeline

# A re-run gives the admin a NEW password and writes it only to .env.azure.
# If GitHub still holds the admin (the switch to the pipeline login was not
# done, or was rolled back), the hourly run keeps the old password and fails.
# So: go on without asking only when GitHub is known to hold a non-admin
# login, or when there is no server yet (the first deploy). Anything else asks.
$serverCount = 0
if ($groupExisted) {
    # Invoke-Az, not the quiet one: if the lookup fails the script stops.
    # A JSON list of names: a query with parentheses can be mangled by a Windows az.cmd.
    $serverJson = Invoke-Az postgres flexible-server list --resource-group $ResourceGroup --query '[].name' --output json
    $serverText = (($serverJson | Out-String).Trim() -replace '\s', '')
    if ($serverText -notmatch '^\[.*\]$') {
        throw 'The server lookup gave an unusable answer (not a JSON list). Stopped before deploying; nothing was changed.'
    }
    $serverCount = if ($serverText -eq '[]') { 0 } else { 1 }
}
if ($serverCount -gt 0) {
    $adminUser = Get-AdminLoginName
    $githubUser = Get-GhVariable 'PGUSER'
    if (Test-ReRunNeedsAsking -GithubUser $githubUser -AdminUser $adminUser) {
        $shown = if ($githubUser) { $githubUser } else { 'unknown (gh could not read it)' }
        Write-Warning ("A server already exists. A re-run gives the admin ($adminUser) a new password, written only to .env.azure. " +
            "GitHub's PGUSER is: $shown. If GitHub still holds the admin, the hourly run keeps the OLD password and fails " +
            'until you run: uv run gridpipe --env-file .env.azure set-github-login --to admin (workflow disabled). ' +
            'If you have not switched to the pipeline login yet, do that first (docs/AZURE_SETUP.md).')
        $go = Read-Host 'Run it anyway? (y/N)'
        if ($go -notmatch '^[yY]') {
            Write-Host 'Stopped before deploying. Nothing was changed on the server.'
            exit 0
        }
    }
}

# --------------------------------------------- 4. identity for GitHub Actions

Write-Host 'Creating the GitHub Actions identity...' -ForegroundColor Cyan
$appId = Invoke-Az ad app list --display-name $AppName --query '[0].appId' --output tsv
if (-not $appId) {
    $appId = Invoke-Az ad app create --display-name $AppName --query appId --output tsv
}

$principalId = Invoke-AzQuiet ad sp show --id $appId --query id --output tsv
if (-not $principalId) {
    $principalId = Invoke-Az ad sp create --id $appId --query id --output tsv
}

# The federated credential says: trust tokens GitHub issues for workflows
# running on this repository's main branch. GitHub proves who it is with a
# short-lived token, so there is no secret to leak or rotate.
#
# Azure compares the token's "subject" with the credential's subject, and
# they must match exactly. GitHub writes the subject in one of two formats:
#   repo:skeptre/gb-grid-pipeline:ref:refs/heads/master             (names)
#   repo:skeptre@<id>/gb-grid-pipeline@<id>:ref:refs/heads/master    (names + IDs)
# Which one a repo gets is decided on GitHub's side, so register both.
function Get-RepoIds {
    # The repo is public, so this works without signing in. For a private
    # repo, fall back to the signed-in gh CLI.
    try {
        return Invoke-RestMethod -Uri "https://api.github.com/repos/$Repo" -TimeoutSec 20
    }
    catch {
        if (Test-GhSignedIn) {
            $ErrorActionPreference = 'Continue'
            $json = & gh api "repos/$Repo" 2>$null
            if ($LASTEXITCODE -eq 0 -and $json) { return $json | ConvertFrom-Json }
        }
        return $null
    }
}

$subjects = [ordered]@{ "github-$Branch" = "repo:${Repo}:ref:refs/heads/$Branch" }
$repoInfo = Get-RepoIds
if ($repoInfo) {
    $ownerName, $repoName = $Repo.Split('/')
    $subjects["github-$Branch-ids"] =
        "repo:${ownerName}@$($repoInfo.owner.id)/${repoName}@$($repoInfo.id):ref:refs/heads/$Branch"
}
else {
    Write-Warning ("Could not read the repository IDs from GitHub. Only the name-based subject " +
        'was registered. If the workflow fails with AADSTS700213, run this script again.')
}

foreach ($credentialName in $subjects.Keys) {
    $existing = Invoke-Az ad app federated-credential list --id $appId --query "[?name=='$credentialName'].name" --output tsv
    if ($existing) { continue }
    $credentialFile = Join-Path ([System.IO.Path]::GetTempPath()) 'gb-grid-federated-credential.json'
    @{
        name      = $credentialName
        issuer    = 'https://token.actions.githubusercontent.com'
        subject   = $subjects[$credentialName]
        audiences = @('api://AzureADTokenExchange')
    } | ConvertTo-Json | Set-Content -Path $credentialFile -Encoding ascii
    Invoke-Az ad app federated-credential create --id $appId --parameters "@$credentialFile" --output none
    Remove-Item $credentialFile
    Write-Host "Trusted GitHub subject: $($subjects[$credentialName])" -ForegroundColor Green
}

$deployerId = Invoke-AzQuiet ad signed-in-user show --query id --output tsv
if (-not $deployerId) { $deployerId = '' }

# ------------------------------------------------------------- 5. password

# This is the ADMIN password. It goes to the Bicep deploy and to .env.azure,
# never to GitHub (see "Running it again" in the header).
$password = New-DatabasePassword

try {
    $myIp = (Invoke-RestMethod -Uri 'https://api.ipify.org' -TimeoutSec 15).Trim()
}
catch {
    $myIp = ''
    Write-Warning 'Could not find your public IP. Add a firewall rule in the portal to connect from this machine.'
}

# --------------------------------------------------------------- 6. deploy

Write-Host 'Deploying storage and PostgreSQL (about 5 to 10 minutes)...' -ForegroundColor Cyan
$deployment = Invoke-Az deployment group create `
    --resource-group $ResourceGroup `
    --name gb-grid `
    --template-file (Join-Path $PSScriptRoot 'main.bicep') `
    --parameters location=$Location `
                 postgresLocation=$PostgresLocation `
                 postgresAdminPassword=$password `
                 pipelinePrincipalId=$principalId `
                 deployerPrincipalId=$deployerId `
                 deployerIp=$myIp `
    --query properties.outputs `
    --output json | ConvertFrom-Json

$storageAccount = $deployment.storageAccountName.value
$container = $deployment.storageContainerName.value
$server = $deployment.postgresServerName.value
$dbHost = $deployment.postgresHost.value
$dbName = $deployment.postgresDatabase.value
$dbUser = $deployment.postgresAdminUser.value

# --------------------------------------------------------------- 7. budget

if ($BudgetEmail) {
    Write-Host 'Creating the budget alert...' -ForegroundColor Cyan
    try {
        Invoke-Az provider register --namespace Microsoft.Consumption --wait | Out-Null
        Invoke-Az deployment group create `
            --resource-group $ResourceGroup `
            --name gb-grid-budget `
            --template-file (Join-Path $PSScriptRoot 'budget.bicep') `
            --parameters budgetContactEmail=$BudgetEmail budgetAmount=$BudgetAmount `
            --output none
        Write-Host "Budget created: email at 50% of $BudgetAmount spent and when the forecast passes 100%." -ForegroundColor Green
    }
    catch {
        Write-Warning ('Budget not created. Free-trial subscriptions often cannot have budgets. ' +
            'Run again with -BudgetEmail after upgrading to pay-as-you-go. Everything else is in place.')
    }
}

# ---------------------------------------------------------- 8. .env.azure

$envFile = Join-Path (Split-Path $PSScriptRoot -Parent) '.env.azure'
@"
# Written by infra/deploy.ps1. Git-ignored. Do not commit or share.
PGHOST=$dbHost
PGPORT=5432
PGUSER=$dbUser
PGPASSWORD=$password
PGDATABASE=$dbName
PGSSLMODE=require
GRIDPIPE_STORE=azure
AZURE_STORAGE_ACCOUNT=$storageAccount
AZURE_STORAGE_CONTAINER=$container
"@ | Set-Content -Path $envFile -Encoding ascii
Write-Host "Connection details saved to $envFile" -ForegroundColor Green

# -------------------------------------------------------------- 9. GitHub

# Not set here: PGUSER and PGPASSWORD. They are the pipeline's own login, set by
# `gridpipe set-github-login` (see "Running it again" in the header).
$secrets = [ordered]@{
    AZURE_CLIENT_ID       = $appId
    AZURE_TENANT_ID       = $tenantId
    AZURE_SUBSCRIPTION_ID = $subscriptionId
}
$variables = [ordered]@{
    AZURE_RESOURCE_GROUP  = $ResourceGroup
    AZURE_POSTGRES_SERVER = $server
    AZURE_STORAGE_ACCOUNT = $storageAccount
    PGHOST                = $dbHost
    PGDATABASE            = $dbName
}

if (Test-GhSignedIn) {
    Write-Host "Setting GitHub secrets and variables on $Repo..." -ForegroundColor Cyan
    foreach ($name in $secrets.Keys) {
        # --body, not a pipe: PowerShell adds a newline when piping to a
        # native command, and that newline would end up inside the secret.
        gh secret set $name --repo $Repo --body $secrets[$name]
        if ($LASTEXITCODE -ne 0) { throw "Could not set the GitHub secret $name" }
    }
    foreach ($name in $variables.Keys) {
        gh variable set $name --repo $Repo --body $variables[$name]
        if ($LASTEXITCODE -ne 0) { throw "Could not set the GitHub variable $name" }
    }
}
else {
    Write-Warning 'The gh CLI is not installed or not signed in, so GitHub was not configured.'
    Write-Host "Add these at https://github.com/$Repo/settings/secrets/actions" -ForegroundColor Yellow
    Write-Host '  Secrets:'
    Write-Host "    AZURE_CLIENT_ID       = $appId"
    Write-Host "    AZURE_TENANT_ID       = $tenantId"
    Write-Host "    AZURE_SUBSCRIPTION_ID = $subscriptionId"
    Write-Host '  Variables:'
    foreach ($name in $variables.Keys) {
        Write-Host "    $name = $($variables[$name])"
    }
}

Write-Host ''
Write-Host 'Done.' -ForegroundColor Green
Write-Host "  Storage account : $storageAccount ($Location)"
Write-Host "  PostgreSQL      : $dbHost ($PostgresLocation)"
Write-Host ''
if ($serverCount -eq 0) {
    Write-Host 'Next steps (new server). Keep the Pipeline workflow disabled until you have done them:' -ForegroundColor Yellow
    Write-Host '  1. uv run gridpipe --env-file .env.azure setup-pipeline-login --rehearse'
    Write-Host '  2. uv run gridpipe --env-file .env.azure setup-pipeline-login'
    Write-Host '  3. uv run gridpipe --env-file .env.pipeline set-github-login --to pipeline'
    Write-Host '  Then enable the workflow. See docs/AZURE_SETUP.md.'
    Write-Host 'GitHub has no database login yet: the hourly run fails until you do them.' -ForegroundColor Yellow
}
else {
    Write-Host "The pipeline's own login was not touched. The new admin password is only in .env.azure."
}
Write-Host ''

