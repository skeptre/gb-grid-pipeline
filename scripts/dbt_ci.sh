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
# The samples have no fetch time in their names, so each file is replayed on
# its own with --fetched-at (the option is for one file per call).
for source in fuelhh demand windfor freq carbon_regional; do
  for file in "$F"/"${source}"_*.json; do
    uv run gridpipe replay --source "$source" --fetched-at 2026-12-14T00:00:00Z "$file"
  done
done

# The samples are old, so check their days explicitly and switch off the
# "recent days must exist" check. Source freshness is not checked here.
uv run dbt build --project-dir dbt --profiles-dir dbt \
  --vars '{period_check_start: "2026-01-01", missing_day_check_days: 0}'
