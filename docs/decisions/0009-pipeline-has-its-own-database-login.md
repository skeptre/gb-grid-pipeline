# 0009. The pipeline has its own database login

**Status:** accepted, 15 Dec 2026. Partly supersedes 0006.

## Decision

The hourly run signs in as `gridpipe`, a PostgreSQL login that is not an admin.
`deploy.ps1` no longer puts the admin login into GitHub. The admin password
stays on the owner's computer (`.env.azure`). GitHub's existing `PGUSER`
variable and `PGPASSWORD` secret now hold the pipeline login, set by
`gridpipe set-github-login`, so no workflow file changes.

## What the login is

- It owns the project schemas (`ops`, `bronze`, `silver`, `intermediate`, `gold`,
  `dq_failures`, `analytics`) and everything in them: tables, views, sequences,
  functions.
- Database rights: `CONNECT`, `CREATE`, `TEMPORARY` on this database only.
- Not a superuser, cannot create roles or databases, not in `azure_pg_admin`,
  connection limit 20.

## Why ownership

The pipeline runs migrations (`ALTER TABLE`, `CREATE OR REPLACE FUNCTION`) and
dbt rebuilds its views and tables by renaming and dropping them. Only an owner
can do that. Giving the login read and write grants on admin-owned objects
would fail on the first migration ("must be owner"). A NOLOGIN owner with
`SET ROLE` has the same power with more parts. So the login owns the objects.

## Why the database CREATE right

`apply_migrations` starts every run with `CREATE SCHEMA IF NOT EXISTS ops`.
PostgreSQL checks the database `CREATE` right before it checks whether the
schema exists, so without it even this statement fails with "permission denied
for database" (tested on PostgreSQL 16). dbt needs it only for a schema that
does not exist yet.

Fallback if Azure does not let the admin grant it: change the runner to skip
`CREATE SCHEMA` when `to_regnamespace('ops')` is not null, and also skip the
database CREATE grant itself (it would fail first). This is not built: the
required rehearsal shows whether it is needed.

## Names are deliberately not secret

The server, user and database names stay GitHub variables, in line with the
public status page. The storage account name is in the same public logs and
shares its suffix with the server name, so hiding the server name alone would
not work. The secret is the password. (A secret `PGUSER` would also mask the
word `gridpipe` in every log line.)

## What can go wrong, and how it is caught

- **Drift.** Anything run with the admin's file creates admin-owned objects, and
  the next hourly run fails on them. The docs send every writing command to
  `.env.pipeline`; `setup-pipeline-login --check` reports drift (exit 3, and
  every schema with its owner); running the setup without flags repairs it.
- **A shell that still holds the other login.** An env file never overrides the
  shell. `gridpipe` exits 2 when `--env-file` disagrees with PG settings already
  in the shell, and `set-github-login` reads only its file.
- **The admin runs the login's code.** The login owns the tables, so a trigger or
  function it (or an attacker holding its password) adds there runs with the
  rights of whoever uses it next, including the admin. Three things limit this:
  the admin tool pins `search_path = pg_catalog, pg_temp` and qualifies every
  built-in, so a look-alike function in `public` or in a schema named after the
  admin never runs; all admin work on those tables goes through
  `.env.pipeline`, not the admin file; and after a suspected leak the answer is
  to rotate the password, never to fall back to the admin.
- **A wrong login in a run.** After the switch, `COMMENT ON SCHEMA ops` holds
  `gridpipe-login=<name>`, and `migrate`, `run`, `backfill`, `replay`, `status` and `record-dbt-results` refuse
  any other login, or a login with CREATEROLE or SUPERUSER. It needs no
  migration and no change under `.github/`. `set-github-login --to admin` and
  `--undo` clear it. It catches mistakes, not an attacker who holds the login:
  the login owns `ops` and can clear the comment. Against that, rotate the
  password.
- **Range types.** The switch moves ownership of types, but the constructor
  functions of a range type belong to the bootstrap superuser and cannot be
  moved, so a range type would break the switch. The project has none today;
  add none without changing this.
- **A re-run of `deploy.ps1`** gives the admin a new password written only to
  `.env.azure`. If GitHub still held the admin, runs would fail; so the script
  asks unless GitHub is known to hold a non-admin login.
- **Azure differences** (who owns the database, `createrole_self_grant`) cannot
  be tested here, so `--rehearse` runs the whole change on the real server, tests
  it as the login, and rolls back.

## Not chosen

Entra tokens for the database (not asked for; see 0006's next step), a secret
`PGUSER`, reusing the admin password for the login.
