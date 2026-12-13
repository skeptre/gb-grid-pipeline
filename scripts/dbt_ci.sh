#!/usr/bin/env bash
# Load every recorded API sample into a fresh test database, then build and
# test all dbt models. Used by CI; also runs locally against PostgreSQL 16.
#
#   PGHOST=localhost PGUSER=grid PGPASSWORD=grid PGDATABASE=gridpipe_test scripts/dbt_ci.sh
set -euo pipefail

case "${PGDATABASE:-}" in
  *_test) ;;
  *) echo "PGDATABASE must end with _test (this script drops every pipeline schema)" >&2; exit 1 ;;
esac

cd "$(dirname "$0")/.."
F=tests/fixtures

psql -q -c 'DROP SCHEMA IF EXISTS ops, bronze, silver, intermediate, gold, dq_failures, analytics CASCADE'
uv run gridpipe migrate
uv run gridpipe replay --source fuelhh "$F"/fuelhh_*.json
uv run gridpipe replay --source demand "$F"/demand_*.json
uv run gridpipe replay --source windfor "$F"/windfor_*.json
uv run gridpipe replay --source freq "$F"/freq_*.json
uv run gridpipe replay --source carbon_regional "$F"/carbon_regional_*.json

# The samples are old, so check their days explicitly and switch off the
# "recent days must exist" check. Source freshness is not checked here.
uv run dbt build --project-dir dbt --profiles-dir dbt \
  --vars '{period_check_start: "2026-01-01", missing_day_check_days: 0}'
