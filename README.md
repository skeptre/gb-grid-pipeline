# gb-grid-pipeline

A data pipeline for live data from the Great Britain electricity grid.

Every hour it loads half-hourly generation by fuel type, demand, wind
forecasts, grid frequency and regional carbon intensity forecasts. It keeps
every revision of every figure, tests the data with dbt, raises an alert when
a run fails, and publishes a small status page.

It runs on Azure (PostgreSQL and Blob Storage), scheduled by GitHub Actions.

**Status: under construction.** The pieces arrive as a stack of pull requests:

| PR | Phase | What |
| --- | --- | --- |
| 0 | Azure | Infrastructure as code and a one-command deploy |
| 1 | Ingest | API client, raw archive, bronze tables, watermarks, backfill |
| 2 | dbt | Silver and gold models, data tests, freshness |
| 3 | Schedule | Hourly run in Azure |
| 4 | Monitoring | Alerts, test history, status page, runbook |
| 5 | Hardening | Docker image, Dependabot, decision notes, full write-up |

- Azure setup: [docs/AZURE_SETUP.md](docs/AZURE_SETUP.md)

## Data sources

- Elexon Insights Solution API (BMRS data). No API key.
- NESO Carbon Intensity API. No API key. CC BY 4.0.

Exact attribution statements are added with the full write-up.
