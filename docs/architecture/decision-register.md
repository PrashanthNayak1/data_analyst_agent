# Decision Register

Every significant architecture or dependency decision is recorded here. Once approved, each decision becomes an individual ADR file (`docs/adr/NNNN-title.md`, Michael Nygard format: Context → Decision → Consequences) in Phase 1.

Phase 0 package and all proposed decisions approved by the project lead on 2026-12-08.

Statuses: **Proposed** → **Approved** / **Rejected** / **Superseded**.

| ID | Decision | Recommendation | Alternatives | Status |
|---|---|---|---|---|
| D-01 | Architectural style | Modular monolith (`api` + `worker` processes from one codebase) | Microservices; single process | **Approved** (2026-12-08) |
| D-02 | Python version & environment tool | **Python 3.13**, managed with **uv** (lock file committed) | Python 3.14 (installed default); pip-tools + venv; Poetry | **Approved** (2026-12-08) |
| D-03 | Agent orchestration | **LangGraph** for orchestration; deterministic-first rule; LangChain only selectively | OpenAI Agents SDK; hand-written state machine | **Approved** (2026-12-08) |
| D-04 | NL→SQL approach | **Semantic-first**: LLM emits typed `QueryIntent`, compiled deterministically; validated SQL fallback (sqlglot) behind a feature flag | Direct LLM text-to-SQL | **Approved** (2026-12-08) |
| D-05 | Tenancy model | `org_id` + RLS on metadata; **schema-per-organisation** warehouse with per-org read-only roles | Shared tables with `org_id` only; database-per-tenant | **Approved** (2026-12-08) |
| D-06 | Background jobs | **PostgreSQL-backed queue** (`SKIP LOCKED`); no Redis initially | Celery + Redis/Valkey; ARQ; Dramatiq; procrastinate library | **Approved** (2026-12-08) |
| D-07 | LLM provider access | **Own thin adapter** over official OpenAI and Gemini SDKs | LiteLLM; LangChain chat models | **Approved** (2026-12-08) |
| D-08 | LLM observability | OpenTelemetry + own usage tables always; **Langfuse Cloud** (synthetic data only) as trace UI in dev | Self-hosted Langfuse; Arize Phoenix; LangSmith | **Approved** (2026-12-08) |
| D-09 | Embedding model | Decide in Phase 8 (provider embedding model; dimension recorded per chunk) | Local sentence-transformers model | Deferred (approved to defer) |
| D-10 | Early validation UI | **No Streamlit**: Swagger UI + CLI demo scripts until React in Phase 10 | Streamlit internal UI in Phases 3–9 | **Approved** (2026-12-08) |
| D-11 | Authentication | Local auth (Argon2id + short JWT + rotating refresh) behind an interface swappable for OIDC | Keycloak; Auth0/Clerk/Entra ID; fastapi-users | Approved in principle — final confirmation in Phase 11 |
| D-12 | Report formats | Markdown + HTML in Phase 9, PDF via WeasyPrint in container | DOCX; PPTX | **Approved** (2026-12-08) |
| D-13 | Cloud provider | Decide in Phase 13 (low-cost serverless containers + managed Postgres) | AWS / Azure / GCP | Deferred (approved to defer) |
| D-14 | Source hosting | Git from Phase 1; **GitHub repository** for CI (private until you choose to publish) | GitLab; local only | **Approved** (2026-12-08) |
| D-15 | Phase order changes | Tenancy model in Phase 2, evidence model in Phase 3, swap NL analytics before orchestration, tracing from Phase 4, MVP checkpoint | Original order | **Approved** (2026-12-08) |
| D-16 | Primary LLM for development | **OpenAI only** (default `gpt-5-mini`, set by `IE_LLM_MODEL`), behind our own `LLMProvider` adapter so a second provider can be added later without touching agents | Gemini; both from day one | **Approved** (2026-12-08) |
| D-17 | Analytical engine | PostgreSQL for warehouse queries; DuckDB only if profiling misses performance targets | DuckDB/ClickHouse from start | **Approved** (2026-12-08) |
| D-18 | Phase 2 runtime dependencies | sqlalchemy 2, psycopg[binary] 3, alembic, pandas, numpy, openpyxl, charset-normalizer, python-multipart (added when first needed) | asyncpg; Polars | **Approved** (2026-12-08) |
| D-19 | Sync vs async DB access | Synchronous SQLAlchemy in Phase 2 | Async SQLAlchemy + asyncpg | **Approved** (2026-12-08) |
| D-20 | Database in tests | Real PostgreSQL: Compose container locally (`insight_engine_test`), service container in CI | testcontainers; SQLite | **Approved** (2026-12-08) |
| D-21 | Development identity | Seeded dev org/user, allowed only when `IE_ENVIRONMENT` is local/test | Minimal real login now | **Approved** (2026-12-08) |
| D-22 | Upload limits | 100 MB, 2 M rows, 500 columns per file; configurable | Other limits | **Approved** (2026-12-08) |
| D-23 | Metric expression language | Restricted SQL-expression subset parsed and allowlisted with sqlglot | Own parser; Cube / dbt MetricFlow | **Approved** (2026-12-08) |
| D-24 | Analytical query execution role | Login role `ie_query`, NOINHERIT member of each org reader role; `SET LOCAL ROLE` in a read-only transaction | Per-org login roles; query as `ie_ingest` | **Approved** (2026-12-08) |
| D-25 | Evidence and query audit before analysis runs | Tables now with nullable `run_id` and a `context` field | Wait for Phase 6 | **Approved** (2026-12-08) |
| D-26 | PostgreSQL connector | Snapshot import through the ingestion pipeline; Fernet-encrypted credentials; host allowlist | Live federated queries; defer | **Approved** (2026-12-08) |
| D-27 | Fiscal calendar | Org setting `fiscal_year_start_month` | `fiscal_calendars` table | **Approved** (2026-12-08) |
| D-28 | REST connector | Defer to after the MVP checkpoint | Generic JSON connector now | **Approved** (2026-12-08) |
| D-29 | Phase 3 dependencies | sqlglot, cryptography (if D-26), hypothesis (dev) | No property testing | **Approved** (2026-12-08) |
