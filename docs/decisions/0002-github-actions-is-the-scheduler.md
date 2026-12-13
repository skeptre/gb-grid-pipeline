# 0002. GitHub Actions is the scheduler

**Status:** accepted, 13 Dec 2026

## Context

The pipeline runs once an hour, for a few minutes. The earlier retail
project used Prefect, and Azure offers Data Factory, Functions and
Container Apps Jobs.

## Decision

A scheduled GitHub Actions workflow runs a plain CLI (`gridpipe`). There is
no separate orchestrator.

## Why

- One hourly job with five steps does not need a DAG engine.
- No server to run or pay for. Public repositories get Actions minutes free.
- Sign-in to Azure uses OIDC: no stored client secret.
- The run log, the alert (a GitHub issue) and the code live in one place.

## Consequences

- Scheduled runs can start late at busy times, and GitHub turns off
  schedules after 60 days without repository activity. The status page
  shows when it has not been refreshed, and an optional external health
  check emails when runs stop.
- Runners get a new IP every run, so each run opens and closes its own
  database firewall rule.
- If this grows to many jobs with dependencies, move the same CLI into
  Airflow, Dagster or Azure Container Apps Jobs. The Docker image makes
  that a small step.
