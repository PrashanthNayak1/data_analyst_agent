# 06 — Database Design Proposal

Status: **Proposed**. No database is created in Phase 0. Tables are created via Alembic migrations from Phase 2 onward.

## 1. One PostgreSQL cluster, three logical areas

| Area | PostgreSQL schema(s) | Contents | Managed by |
|---|---|---|---|
| **Application metadata** | `app` | Orgs, users, datasets, metrics, runs, evidence, audit | Alembic migrations (static schema) |
| **Warehouse** | `wh_<org_short_id>` — one per organisation | Ingested business data tables, one table per dataset version | Ingestion code at runtime (dynamic schema) |
| **Knowledge** | `kb` | Documents, chunks, embeddings (pgvector) | Alembic migrations |
| **Agent checkpoints** | `lg` | LangGraph checkpoint tables | LangGraph's own setup (pinned version) |

Why this split matters:
- **Alembic manages only static structure.** Customer datasets have arbitrary columns known only at upload time, so warehouse tables are created by ingestion code, recorded in `app.dataset_versions`, and never touched by migrations.
- **Schema-per-organisation in the warehouse** gives a hard boundary for analytical SQL: the read-only role for org A is granted `USAGE` only on `wh_a`. Even a validated-but-wrong query cannot reach org B.
- Metadata tables carry `org_id` on every tenant-owned row and use **Row-Level Security (RLS)** as a second line of defence behind application filtering.

Alternative considered: separate databases per tenant — strongest isolation but heavy operationally (connections, migrations ×N). Schema-per-tenant is the middle ground; documented in D-05.

## 2. Database roles (least privilege)

| Role | Can | Cannot |
|---|---|---|
| `ie_migrator` | DDL on `app`, `kb`, `lg` | Used only by migrations/CI, never by the running app |
| `ie_app` | DML on `app`, `kb`, `lg`; subject to RLS | DDL; access `wh_*` |
| `ie_ingest` | Create/insert tables in `wh_*` | Read `app` secrets columns |
| `ie_reader_<org>` | `SELECT` on `wh_<org>` only; `default_transaction_read_only = on`; `statement_timeout` set | Anything else |
| `ie_query` (3b) | Log in; `SET LOCAL ROLE ie_reader_<org>` (member `WITH INHERIT FALSE, SET TRUE`); `CONNECT` | Read anything without switching role; DDL; `app` schema; switch to application roles |

## 3. Entity-relationship overview (`app` schema)

```mermaid
erDiagram
    ORGANIZATION ||--o{ MEMBERSHIP : has
    USER ||--o{ MEMBERSHIP : has
    ORGANIZATION ||--o{ GROUP : has
    GROUP ||--o{ GROUP_MEMBER : has
    ORGANIZATION ||--o{ DATA_SOURCE : owns
    DATA_SOURCE ||--o{ DATASET : produces
    DATASET ||--o{ DATASET_VERSION : versions
    DATASET_VERSION ||--o{ DATASET_COLUMN : has
    DATASET_COLUMN ||--o| COLUMN_PROFILE : profiled_by
    DATASET_VERSION ||--o{ QUALITY_REPORT : assessed_by
    QUALITY_REPORT ||--o{ QUALITY_ISSUE : contains
    DATASET ||--o{ DATASET_PERMISSION : grants
    ORGANIZATION ||--o{ SEMANTIC_MODEL : defines
    SEMANTIC_MODEL ||--o{ METRIC_DEFINITION : contains
    SEMANTIC_MODEL ||--o{ DIMENSION_DEFINITION : contains
    METRIC_DEFINITION ||--o{ METRIC_VERSION : versions
    LINEAGE_EDGE }o--|| DATASET_VERSION : references
    USER ||--o{ CONVERSATION : starts
    CONVERSATION ||--o{ ANALYSIS_RUN : contains
    ANALYSIS_RUN ||--o{ RUN_STEP : has
    ANALYSIS_RUN ||--o{ EVIDENCE_RECORD : produces
    ANALYSIS_RUN ||--o{ APPROVAL_REQUEST : may_need
    ANALYSIS_RUN ||--o{ REPORT : produces
    ANALYSIS_RUN ||--o{ LLM_USAGE : consumes
    ANALYSIS_RUN ||--o{ QUERY_AUDIT : executes
    ORGANIZATION ||--o{ AUDIT_EVENT : logs
    ORGANIZATION ||--o{ JOB : queues
```

## 4. Table catalogue (key columns only)

Conventions: UUIDv7 `id` PK; `org_id` FK on every tenant-owned table; `created_at`/`updated_at` `timestamptz` (UTC); soft delete via `deleted_at` where needed; `jsonb` only for genuinely variable structures.

### Identity and access
| Table | Key columns | Notes |
|---|---|---|
| `organizations` | id, name, slug, warehouse_schema, settings jsonb, llm_policy jsonb | `llm_policy`: allowed providers, data-sharing level, budgets |
| `users` | id, email (unique, citext), password_hash, status, last_login_at | Password hash with Argon2id if local auth (D-11) |
| `memberships` | user_id, org_id, role (`org_admin`/`data_steward`/`analyst`/`viewer`) | Unique (user_id, org_id) |
| `groups`, `group_members` | id, org_id, name / group_id, user_id | |
| `api_keys` | id, org_id, user_id, key_hash, scopes, expires_at | Only hash stored |

### Data sources and datasets
| Table | Key columns | Notes |
|---|---|---|
| `data_sources` | id, org_id, kind (`upload`/`postgres`/`rest`), name, config jsonb, secret_ref, health_status, last_success_at, failure_count | Credentials encrypted (envelope encryption); `secret_ref` points to encrypted blob |
| `datasets` | id, org_id, source_id, name, description, owner_user_id, tags[], classification, current_version_id, certified bool | |
| `dataset_versions` | id, dataset_id, version_no, warehouse_table, checksum, row_count, schema_snapshot jsonb, ingestion_job_id, watermark, status | Immutable after `ready` |
| `dataset_columns` | id, version_id, name, ordinal, physical_type, semantic_type, is_pii, sensitivity, description | |
| `column_profiles` | column_id, null_count, distinct_count, min, max, mean, median, stddev, top_values jsonb, histogram jsonb | |
| `quality_rules` | id, dataset_id, rule_type, config jsonb, severity | |
| `quality_reports` / `quality_issues` | report: version_id, score, blocking_count / issue: rule_id, column, severity, count, sample_row_ids jsonb | |
| `dataset_permissions` | id, org_id, dataset_id, user_id, level (`reader`/`editor`/`owner`), granted_by | Built in 3a (migration 0004). No grants = visible org-wide; grants to groups deferred until groups exist (Phase 11) |
| `column_annotations` | id, org_id, dataset_id, column_name, description, semantic_type, classification (`public`/`internal`/`sensitive`/`pii`, NULL = not reviewed), updated_by | Built in 3a. Keyed by name so steward decisions survive new versions |
| `lineage_edges` | id, org_id, from_type, from_id, to_type, to_id, relation | Generic directed graph (source→version→metric→run→report). Built in 3a: source→version, version→quality report |

### Semantic layer
| Table | Key columns | Notes |
|---|---|---|
| `semantic_models` | id, org_id, name, version | Entities and joins |
| `semantic_entities` | id, model_id, dataset_id, primary_key, time_column | |
| `semantic_joins` | from_entity, to_entity, keys jsonb, cardinality | Join paths are allowlisted, not inferred at query time |
| `dimension_definitions` | id, model_id, entity_id, name, column_expr, type, synonyms[] | |
| `metric_definitions` / `metric_versions` | name, owner, synonyms[] / expression (restricted DSL), filters, grain, unit, format, valid_from | Versioned so old reports stay reproducible |

### Analysis runs and evidence
| Table | Key columns | Notes |
|---|---|---|
| `conversations` | id, org_id, user_id, title | |
| `analysis_runs` | id, conversation_id, request_text, plan jsonb, status, budget jsonb, code_version, model_config jsonb, started_at, finished_at | |
| `run_steps` | id, run_id, step_key, type, status, attempt, input_hash, output_ref, error jsonb, duration_ms | `step_key` + `input_hash` → idempotency |
| `evidence_records` | id, run_id, kind, inputs jsonb, method jsonb, outputs jsonb, result_hash | Append-only |
| `query_audit` | id, org_id, user_id, run_id, intent jsonb, sql_text, sql_hash, params jsonb, dataset_version_ids[], rows, duration_ms, status, rejection_reason | Every validated **and** rejected query |
| `approval_requests` | id, run_id, action, details jsonb, status, decided_by, decided_at | |
| `reports` | id, run_id, title, format, storage_key, verification_status | |
| `forecast_runs` | id, run_id, metric, model, params, backtest_metrics jsonb | |
| `llm_usage` | id, org_id, user_id, run_id, provider, model, prompt_tokens, completion_tokens, cost_usd, latency_ms, purpose | Source of cost dashboards |

### Platform
| Table | Key columns | Notes |
|---|---|---|
| `jobs` | id, org_id, type, payload jsonb, status, attempts, max_attempts, run_after, locked_by, locked_at, idempotency_key (unique) | Claimed with `FOR UPDATE SKIP LOCKED` |
| `audit_events` | id, org_id, actor_id, action, target_type, target_id, details jsonb, ip, prev_hash, hash | Append-only; optional hash chain for tamper evidence |

## 5. Knowledge schema (`kb`)
| Table | Key columns |
|---|---|
| `documents` | id, org_id, title, mime_type, storage_key, checksum, classification, uploaded_by |
| `document_permissions` | as `dataset_permissions` |
| `chunks` | id, document_id, org_id, ordinal, text, section, page, token_count, `tsv tsvector`, `embedding vector(N)`, embedding_model |

Indexes: HNSW on `embedding` (cosine), GIN on `tsv` (keyword search for hybrid retrieval), B-tree on (org_id, document_id). `N` depends on the chosen embedding model (D-09); changing models requires re-embedding, so `embedding_model` is stored per chunk.

## 6. Warehouse tables (dynamic)

- Naming: `wh_<org>.ds_<dataset_short_id>_v<version_no>` plus a view `wh_<org>.<dataset_name>` pointing at the current version → analyses can pin versions, users see friendly names.
- Loaded with `COPY` for speed; columns typed from detection results; a technical `_ingested_at` and `_row_id` column added.
- Indexes created on detected time columns and declared keys.
- Old versions retained per retention policy, then dropped (metadata kept).

## 7. Migrations, transactions, integrity

- Alembic migrations for `app` and `kb`; every migration has a downgrade; CI runs upgrade → downgrade → upgrade on an empty database.
- Foreign keys enforced; check constraints for enums/statuses; unique constraints for idempotency keys.
- Unit-of-work pattern: one transaction per request or per job step.
- Backups: `pg_dump` in dev; managed point-in-time recovery in cloud.

## 8. Implementation notes (Phase 2a, as built)

- Roles and databases are created by `infra/postgres/init/01-roles-and-databases.sh` (Docker first start and CI). `ie_migrator` owns both databases (`insight_engine`, `insight_engine_test`); `PUBLIC` has no connect right.
- Migration `0001` creates the `app` schema, the `citext` extension, all Phase 2a tables, and the security model. `alembic_version` lives in `public`; `ie_app` may only read it (readiness check).
- RLS: policy `tenant_isolation` on every tenant table plus `organizations`, comparing `org_id` with `NULLIF(current_setting('app.current_org_id', true), '')::uuid`. `users` has policy `members_of_current_org`. Policies target `ie_app`; the owner role is deliberately not forced (`FORCE ROW LEVEL SECURITY` is off) so migrations, seeding and SECURITY DEFINER functions work.
- `app.resolve_identity(email, org_slug)`: SECURITY DEFINER function with a pinned `search_path`; the only way for `ie_app` to look up a membership before a tenant context exists. Uses `OPERATOR(public.=)` for case-insensitive `citext` comparison.
- The tenant context is set per transaction by `UnitOfWork` with `set_config(..., true)` and cannot leak between pooled connections (tested).
- Not yet built in 2a: quality tables (2c).

### Phase 2b additions (as built)

- `ie_ingest` has `CREATEROLE` and `CREATE` on the database. Existing installs need `infra/postgres/changes/2026-12-08-ingest-role.sql`, run once as `postgres`; the init script only runs on a fresh volume.
- Migration `0002`:
  - `datasets.warehouse_view` (unique per org).
  - `dataset_versions.source_filename`, `source_format`, `malformed_row_count`, `ingestion_report` (JSONB).
  - `app.claim_job(worker, types[], lease_seconds)`: a SECURITY DEFINER function, executable only by `ie_app`. It claims one runnable job of any organisation with `FOR UPDATE SKIP LOCKED`, reclaims jobs whose lease expired, and fails expired jobs with no attempts left.
- Warehouse objects are created by the worker as `ie_ingest`, not by migrations:
  - schema `wh_<org>`;
  - NOLOGIN role `ie_reader_<org>`, which gets `USAGE` on the schema and `SELECT` on its tables and views by default privileges;
  - table `ds_<12 hex>_v<n>` with `_row_id` (identity primary key), `_source_line`, and the typed columns;
  - view `<dataset>` holding the current version's user columns.
- `ie_app` has **no** warehouse privileges (tested). Phase 4 will run analytical queries under the org's reader role.
- §6 above planned an `_ingested_at` column. It was replaced by `_source_line`, because the load time already lives in `dataset_versions.created_at`. Indexes on time columns are deferred to profiling (2c).
- Not atomic across the two connections, by design: the table is committed first, then metadata (`ie_app`), then the view swap. Failures mark the version `failed` and drop the table; a retried job reuses its version row (`ingestion_job_id`).

### Phase 2c additions (as built)

- Migration `0003`:
  - `column_profiles`: one row per column of a version; replaced on re-run.
  - `quality_rules`: per dataset; `rule_type` is one of not_null, range, allowed_values, regex, unique, freshness; `severity` is one of blocking, warning, info.
  - `quality_reports`: one per assessment run, so history is kept; holds `score`, `passed` and a `summary` JSONB with score components, missing values by column and by period, and exact duplicates.
  - `quality_issues`: each issue carries samples with warehouse `_row_id` and `_source_line`.
  - All four tables are tenant-owned, with the same `tenant_isolation` RLS policy (tested by the existing RLS coverage test).
- Assessment runs as job `assess_version`, enqueued in the same transaction that marks a version ready. It reads the warehouse as `ie_ingest` in a **read-only** transaction and stores results as `ie_app`.
- A new current version resets `datasets.certified`. Certification is refused while the latest report of the current version has a blocking issue.
- Referential-integrity rules (FR-DQ-04) are deferred to Phase 3: they need declared relationships between datasets, which arrive with the semantic layer.

### Phase 3b additions (as built)

The planned `semantic_models` / `dimension_definitions` / `metric_definitions` tables were simplified: one model per organisation, so no model table.

| Table | Key columns | Notes |
|---|---|---|
| `semantic_entities` | id, org_id, dataset_id (unique), name, primary_key, time_column | The primary key must be unique and non-null in the current profile when declared |
| `semantic_joins` | from_entity_id, to_entity_id, from_column | Always points at the target's primary key, so every join is many-to-one. Unique per entity pair, no self-joins. The graph must stay unambiguous (one path between two entities) |
| `semantic_dimensions` | entity_id, name, column, label, synonyms | Shares one namespace with metrics |
| `metrics` | name, entity_id, owner_user_id, current_version_no | |
| `metric_versions` | metric_id, version_no, kind (simple/derived), expression, filter, unit, format, synonyms, definition_hash | **Append-only** (`ie_app`: SELECT, INSERT). A new version only when the canonical definition changes |
| `query_audit` | user_id, run_id, status (succeeded/rejected/failed), intent, sql_text, sql_hash, params, dataset_version_ids, metric_version_ids, row_count, truncated, duration_ms, error | **Append-only**. Each attempt written in its own transaction, so rejected and failed queries are kept too |

- Migration `0005`; all six tables carry the `tenant_isolation` RLS policy.
- Queries join the **versioned tables** (`ds_<id>_v<n>`), not the dataset views, so a result names the exact versions it read.
- `ensure_org_warehouse` grants each new reader role to `ie_query`. Existing installations run `infra/postgres/changes/2026-12-08-query-role.sql` once.

### Phase 3c additions (as built)

| Table | Key columns | Notes |
|---|---|---|
| `evidence_records` | user_id, kind (query/tool), name, query_audit_id, inputs, method, outputs, result_hash, dataset_version_ids, metric_version_ids, run_id, context | **Append-only**. Exactly one per returned query or tool result. `result_hash` = SHA-256 of the canonical JSON outputs |

- Migration `0006`: the table, its RLS policy, and two new lineage node types, `metric_version` and `evidence`. Edges `dataset_version → evidence` and `metric_version → evidence` (`used_by`) are written in the same transaction as the record.
- The planned `kind` values `calculation`, `forecast`, `anomaly` and `retrieval` arrive with the phases that produce them.
- Read access: the author and organisation admins, and only while they can read every dataset the record used.

### Phase 4 additions (as built)

| Table | Key columns | Notes |
|---|---|---|
| `llm_usage` | user_id, run_id, trace_id, provider, model, purpose, prompt_name, prompt_version, prompt_sha256, attempt, status (succeeded/invalid_output/failed), input_tokens, cached_input_tokens, output_tokens, cost_usd, latency_ms, error | **Append-only**. One row per provider call, retries and failed calls included. No prompt or answer text is stored (questions may hold sensitive data) |

- Migration `0007`: the table and its `tenant_isolation` RLS policy; `ie_app` may only insert and read.
- `cost_usd` is computed from `llm/pricing.py` (OpenAI's list prices, dated in the file); it is NULL for a model without a known price.
- Denied tool calls are written to `audit_events` as `security.tool_call_denied`.

## 9. Open questions
- D-05 confirm schema-per-org warehouse + RLS for metadata.
- D-09 embedding model/provider → vector dimension.
- Whether a `fiscal_calendars` table is needed in MVP (likely yes for "last quarter" in non-calendar fiscal years — proposed as S priority in Phase 3).
