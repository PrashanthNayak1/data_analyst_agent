-- One-off change for databases created before Phase 2b (the init script
-- only runs on first start). Run as the postgres superuser:
--   docker exec -i insight-engine-postgres-1 psql -U postgres -v ON_ERROR_STOP=1 < infra/postgres/changes/2026-12-08-ingest-role.sql
ALTER ROLE ie_ingest CREATEROLE;
GRANT CREATE ON DATABASE insight_engine TO ie_ingest;
GRANT CREATE ON DATABASE insight_engine_test TO ie_ingest;
