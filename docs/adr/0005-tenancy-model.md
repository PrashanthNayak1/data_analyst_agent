# ADR 0005: Tenancy: org_id + RLS for metadata, schema per organisation for business data

- **Status:** Accepted (2026-12-08)
- **Decision register:** D-05

## Context
Multiple organisations share the platform; cross-tenant leakage is unacceptable.

## Decision
Every tenant-owned metadata row has `org_id`, protected additionally by PostgreSQL row-level security. Business data lives in `wh_<org>` schemas accessed through per-org read-only roles. Introduced in Phase 2.

## Consequences
+ Database-enforced isolation for analytical SQL.
- Dynamic schemas are managed by ingestion code, not Alembic; more roles to manage.
