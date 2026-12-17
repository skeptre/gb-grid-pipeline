<#
.SYNOPSIS
    Deletes everything infra/deploy.ps1 created.

.DESCRIPTION
    Removes the resource group (storage, PostgreSQL, role assignments, budget)
    and the GitHub Actions identity. This cannot be undone: the database and
    the raw files are gone afterwards.

        .\infra\teardown.ps1
#>
[CmdletBinding()]
param(
    [string]$ResourceGroup = 'rg-gb-grid',
    [string]$AppName = 'gh-gb-grid-pipeline',
    [string]$Repo = 'skeptre/gb-grid-pipeline'
)

$ErrorActionPreference = 'Stop'

$accountJson = az account show --output json
if ($LASTEXITCODE -ne 0) {
    throw 'Not signed in to Azure. Run "az login" first.'
}
$account = $accountJson | ConvertFrom-Json

Write-Host "Subscription: $($account.name)" -ForegroundColor Cyan
$answer = Read-Host "Type the resource group name ($ResourceGroup) to delete it and everything in it"
if ($answer -ne $ResourceGroup) {
    Write-Host 'Stopped. Nothing was deleted.'
    exit 0
}

if ((az group exists --name $ResourceGroup) -eq 'true') {
    Write-Host "Deleting $ResourceGroup (a few minutes)..." -ForegroundColor Cyan
    az group delete --name $ResourceGroup --yes
    if ($LASTEXITCODE -ne 0) { throw 'Could not delete the resource group.' }
}
else {
    Write-Host "$ResourceGroup does not exist."
}

$appId = az ad app list --display-name $AppName --query '[0].appId' --output tsv
if ($appId) {
    Write-Host "Deleting the app registration $AppName..." -ForegroundColor Cyan
    az ad app delete --id $appId
    if ($LASTEXITCODE -ne 0) { throw 'Could not delete the app registration.' }
}

Remove-Item (Join-Path (Split-Path $PSScriptRoot -Parent) '.env.azure') -ErrorAction SilentlyContinue
# The pipeline login's file (and the half-written one) names a server that is now gone.
Remove-Item (Join-Path (Split-Path $PSScriptRoot -Parent) '.env.pipeline') -ErrorAction SilentlyContinue
Remove-Item (Join-Path (Split-Path $PSScriptRoot -Parent) '.env.pipeline.tmp') -ErrorAction SilentlyContinue

Write-Host 'Done.' -ForegroundColor Green
Write-Host 'One manual step: the hourly workflow only runs while the AZURE_STORAGE_ACCOUNT'
Write-Host 'variable exists. Delete it so the schedule skips itself instead of failing:'
Write-Host "  https://github.com/$Repo/settings/variables/actions"
Write-Host 'The secret PGPASSWORD (the pipeline login) now points at a server that is gone;'
Write-Host "delete it too, at https://github.com/$Repo/settings/secrets/actions"
