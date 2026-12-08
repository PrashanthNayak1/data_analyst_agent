#!/usr/bin/env bash
# Creates the database roles and databases for Insight Engine.
#
# Runs automatically inside the Postgres container on first start
# (docker-entrypoint-initdb.d), and is run explicitly in CI.
#
# Roles (least privilege, see docs/architecture/06-database-design.md section 2):
#   ie_migrator  owns the databases and schemas; used only by Alembic migrations
#   ie_app       the running application; DML only, subject to row-level security
#   ie_ingest    ingestion worker; creates and owns the per-organisation warehouse
#                schemas (wh_<org>) and their read-only roles (ie_reader_<org>).
#                CREATEROLE is needed for the latter; since PostgreSQL 16 a
#                CREATEROLE role can only manage roles it created itself.
#   ie_query     analytical queries (Phase 3b, D-24). No privileges of its own:
#                NOINHERIT member of every ie_reader_<org> (granted by ie_ingest
#                when it creates the reader role). Each query runs
#                SET LOCAL ROLE ie_reader_<org> in a read-only transaction.
#
# Passwords come from environment variables and are passed to psql as
# variables (:'name'), so they are quoted safely and never spliced into SQL.
set -euo pipefail

: "${IE_MIGRATOR_PASSWORD:?IE_MIGRATOR_PASSWORD must be set}"
: "${IE_APP_PASSWORD:?IE_APP_PASSWORD must be set}"
: "${IE_INGEST_PASSWORD:?IE_INGEST_PASSWORD must be set}"
: "${IE_QUERY_PASSWORD:?IE_QUERY_PASSWORD must be set}"

PSQL=(psql -v ON_ERROR_STOP=1 --no-psqlrc --username "${POSTGRES_USER:-postgres}")

"${PSQL[@]}" --dbname postgres \
  -v migrator_pw="$IE_MIGRATOR_PASSWORD" \
  -v app_pw="$IE_APP_PASSWORD" \
  -v ingest_pw="$IE_INGEST_PASSWORD"   -v query_pw="$IE_QUERY_PASSWORD" <<'SQL'
CREATE ROLE ie_migrator LOGIN PASSWORD :'migrator_pw' NOSUPERUSER NOCREATEDB NOCREATEROLE;
CREATE ROLE ie_app      LOGIN PASSWORD :'app_pw'      NOSUPERUSER NOCREATEDB NOCREATEROLE;
CREATE ROLE ie_ingest   LOGIN PASSWORD :'ingest_pw'   NOSUPERUSER NOCREATEDB CREATEROLE;
CREATE ROLE ie_query    LOGIN PASSWORD :'query_pw'    NOSUPERUSER NOCREATEDB NOCREATEROLE NOINHERIT;

CREATE DATABASE insight_engine      OWNER ie_migrator;
CREATE DATABASE insight_engine_test OWNER ie_migrator;
SQL

for db in insight_engine insight_engine_test; do
  "${PSQL[@]}" --dbname "$db" -v db="$db" <<'SQL'
-- Nobody may connect unless explicitly granted.
REVOKE ALL ON DATABASE :"db" FROM PUBLIC;
GRANT CONNECT, CREATE, TEMPORARY ON DATABASE :"db" TO ie_migrator;
GRANT CONNECT ON DATABASE :"db" TO ie_app;
GRANT CONNECT, CREATE ON DATABASE :"db" TO ie_ingest;  -- CREATE: warehouse schemas
GRANT CONNECT ON DATABASE :"db" TO ie_query;
-- No role may create objects in the public schema.
REVOKE CREATE ON SCHEMA public FROM PUBLIC;
SQL
done

echo "Insight Engine roles and databases created."
