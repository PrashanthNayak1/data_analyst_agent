-- One-off change for databases created before Phase 3b (the init script only
-- runs on first start). Creates ie_query (D-24) and makes it a member of every
-- existing organisation's reader role. Run as the postgres superuser; choose
-- your own password for anything but a local development machine:
--
--   docker exec -i insight-engine-postgres-1 psql -U postgres -v ON_ERROR_STOP=1 --     -v query_pw=ie_query_dev_password < infra/postgres/changes/2026-12-08-query-role.sql
--
-- Safe to run twice.
SELECT 'CREATE ROLE ie_query LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE NOINHERIT'
WHERE NOT EXISTS (SELECT FROM pg_roles WHERE rolname = 'ie_query')
\gexec
ALTER ROLE ie_query PASSWORD :'query_pw';
GRANT CONNECT ON DATABASE insight_engine TO ie_query;
GRANT CONNECT ON DATABASE insight_engine_test TO ie_query;

-- Reader roles that already exist (new ones are granted by ie_ingest).
-- INHERIT FALSE: ie_query gets the reader's privileges only after SET ROLE.
SELECT format('GRANT %I TO ie_query WITH INHERIT FALSE, SET TRUE', rolname)
FROM pg_roles WHERE rolname LIKE 'ie\_reader\_%'
\gexec
