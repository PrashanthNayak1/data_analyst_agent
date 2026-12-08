# Architecture Decision Records

Each file records one decision: **Context** (why a decision was needed), **Decision** (what we chose) and **Consequences** (trade-offs). ADRs are never rewritten after approval; a changed decision gets a new ADR that supersedes the old one.

Use [template.md](template.md) for new ADRs.

| ADR | Title | Register | Status |
|---|---|---|---|
| [0001](0001-modular-monolith.md) | Modular monolith with api and worker processes | D-01 | Accepted |
| [0002](0002-python-313-and-uv.md) | Python 3.13 managed with uv | D-02 | Accepted |
| [0003](0003-langgraph-orchestration.md) | LangGraph for agent orchestration, deterministic first | D-03 | Accepted |
| [0004](0004-semantic-first-text-to-sql.md) | Semantic-first natural language to SQL | D-04 | Accepted |
| [0005](0005-tenancy-model.md) | Tenancy: org_id + RLS for metadata, schema per organisation for business data | D-05 | Accepted |
| [0006](0006-postgres-job-queue.md) | PostgreSQL-backed job queue | D-06 | Accepted |
| [0007](0007-llm-provider-adapter.md) | Own thin LLM provider adapter | D-07 | Accepted |
| [0008](0008-observability.md) | OpenTelemetry baseline plus Langfuse Cloud for LLM traces in development | D-08 | Accepted |
| [0009](0009-no-streamlit.md) | No Streamlit; Swagger UI and CLI scripts until React | D-10 | Accepted |
| [0010](0010-report-formats.md) | Report formats: Markdown, HTML and PDF | D-12 | Accepted |
| [0011](0011-github-hosting.md) | Git with a private GitHub repository | D-14 | Accepted |
| [0012](0012-phase-order.md) | Revised phase order | D-15 | Accepted |
| [0013](0013-postgres-analytics.md) | PostgreSQL as the analytical engine | D-17 | Accepted |

Deferred decisions (no ADR yet): D-09 embedding model (Phase 8), D-11 authentication details (Phase 11), D-13 cloud provider (Phase 13). D-16 (primary LLM) was decided on 2026-12-08: OpenAI only, behind the ADR-0007 adapter.
