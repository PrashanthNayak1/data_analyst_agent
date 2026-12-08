# 12 — Development Roadmap

Status: **Approved** (2026-12-08, including the phase-order changes in D-15). Each phase follows the change-control loop: inspect → explain → propose → approve → implement → test → review → document → report. No phase starts without your approval.

## 1. Recommended changes to the original phase order

| Change | Reason |
|---|---|
| **Tenancy and identity data model introduced in Phase 2**, hardened in Phase 11 | Adding `org_id` and per-org warehouse schemas later means rewriting every table and query. A minimal "dev user / dev org" context exists from Phase 2; real login comes in Phase 11 |
| **Evidence model introduced in Phase 3** (with analytical tools), not Phase 9 | Traceability must be a property of every calculation from the start |
| **Swap Phases 5 and 6**: secure NL analytics (single focused agent) *before* multi-agent orchestration | Orchestration needs working, trustworthy tools to route to. A single-question pipeline (J2) is the simplest valuable agentic feature and de-risks text-to-SQL early |
| **Basic tracing and usage tracking in Phase 4** (first LLM call), full observability in Phase 12 | You cannot debug or cost-control LLM behaviour without it |
| **Thin end-to-end MVP checkpoint after the new Phase 6** | Proves the architecture works end-to-end before adding breadth |

The table below uses the approved order (D-15).

## 2. Phases with exit criteria

| Phase | Scope | Exit criteria (measured by executed tests/commands) |
|---|---|---|
| **0** Requirements & architecture | This document set | Docs reviewed and decisions approved |
| **1** Engineering foundation | Git init, `.gitignore`, uv + Python 3.13, `pyproject.toml`, package skeleton, config, structured logging, error handling, FastAPI app with health endpoints, ruff/mypy/pytest/pre-commit, import-boundary check, GitHub Actions CI (lint+tests), `.env.example`, ADR files | `pytest` green; `ruff` + `mypy` clean; `/health/live` returns 200; CI passes on first push; invalid config makes startup fail with a clear error |
| **2** Data ingestion & database layer | Docker Postgres+pgvector, Alembic, roles, `app` schema (orgs, users-stub, sources, datasets, versions, columns, profiles, quality, jobs), schema-per-org warehouse, CSV/Excel upload, type detection, profiling, quality rules & reports, versioning, PG job queue + worker, synthetic data generator | 1 M-row CSV ingested < 2 min; type detection ≥ 95 % on fixtures; injected duplicates/missingness reported exactly; migrations up/down in CI; reader role cannot write; second identical upload detected |
| **3** Semantic layer & analytical tools | Metric/dimension definitions, query compiler, catalog search, lineage edges, PII classification, evidence records, KPI/comparison/ranking tools; Postgres connector (read-only); REST connector (S) | Compiler output matches hand-written SQL on ≥ 30 cases; KPI functions property-tested; every tool call writes an evidence record |
| **4** LLM layer & individual agents | Provider adapter (OpenAI + Gemini), structured output validation, prompt registry, token/cost tracking, basic tracing, tool registry with allowlists, Data Retrieval intent agent (single step), Data Quality node | Fake-LLM tests for all failure modes; real-LLM smoke test; disallowed tool call rejected and logged; cost recorded per call |
| **5** Secure NL analytics (was Phase 6) | Conversation API, intent → compile → validate → execute → verify → answer; SQL fallback with sqlglot validator; audit; clarifications; result validation | SQL safety corpus 100 % rejected; intent eval ≥ 85 % result-equivalence; every answer shows SQL + definitions; numeric claim verifier 100 % |
| **— MVP checkpoint** | J1 + J2 end-to-end via API (Swagger) | Demo script runs on fresh database from documented commands |
| **6** LangGraph orchestration (was Phase 5) | Supervisor planner, router, step-check node, budgets, retries, Postgres checkpointer, interrupts for clarification/approval, run status streaming (SSE) | Every graph path reaches terminal state (tests); worker-kill resume test passes; plan eval ≥ 90 % |
| **7** Advanced analytics | Trend/seasonality, contribution & price-volume-mix decomposition, anomaly detection, RCA agent loop, forecasting with back-testing, segmentation | Planted scenarios: RCA top-3 ≥ 80 %, S6 false-cause ≤ 10 %; anomaly P/R ≥ 0.8; forecast MASE < 1 on ≥ 70 % series |
| **8** RAG & business knowledge | Document ingestion, chunking, embeddings (pgvector), hybrid retrieval, citations, RAG-vs-data router, document permissions | recall@5 ≥ 0.8; 100 % valid citations; router ≥ 90 %; injection document causes no out-of-scope action |
| **9** Reporting & visualisation | Chart spec rules, report assembly, evidence appendix, Markdown/HTML/PDF export | J3 report generated with 100 % verified claims; charts validate; PDF opens |
| **10** API completion & React frontend | Remaining endpoints, React app (chat analysis, catalog, dataset detail, dashboards, run trace view, admin pages) | Playwright J1–J3 pass; WCAG AA checks on core pages |
| **11** AuthN, RBAC, audit, security hardening | Login/refresh, roles, dataset/document ACL UI, audit events, rate limiting, security headers, encryption of connector secrets | Isolation suite 0 leaks; RBAC matrix 100 %; injection suite green; scanners clean of criticals |
| **12** Evaluation, observability, reliability | Full eval harness & reports, OpenTelemetry, Langfuse integration, cost dashboards, fault-injection, performance tests | NFR-PERF targets measured; eval dashboard; fault tests green |
| **13** Docker, CI/CD, deployment | Production images, compose full stack, CD pipeline, staging deploy, migrations job, smoke tests | Staging reachable over HTTPS; pipeline deploys on merge; restore drill documented |
| **14** Documentation & portfolio | Architecture guide, ADR review, demo script/video, case study, interview guide | You can present and defend the system end-to-end |

## 3. MVP definition

The MVP (after new Phase 5) is: upload a dataset → see its quality report → ask a revenue question in natural language → get a correct, verified, auditable answer with SQL and definitions shown. Small, but **every trust mechanism is already real**: versioning, quality, semantic layer, SQL safety, evidence, claim verification, audit, cost tracking.

## 4. Pacing guidance

Phases are not equal in size. Phases 2, 6 and 7 are the largest and will likely be split into sub-milestones (e.g. 2a database & migrations, 2b ingestion, 2c profiling & quality). Each sub-milestone ends with tests, a learning-notes update and knowledge-check questions.
