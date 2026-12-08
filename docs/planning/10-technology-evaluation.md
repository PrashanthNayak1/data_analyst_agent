# 10 — Technology Evaluation

Status: **Proposed**. Nothing is installed in Phase 0. Exact versions are chosen and pinned in Phase 1 after checking current releases, Python 3.13 wheel availability and security advisories — version numbers are deliberately **not** guessed here.

## 1. Evaluation criteria

Each technology is scored qualitatively on:

1. **Fit** — does it solve a requirement we actually have?
2. **Maturity & maintenance** — active releases, community, documentation.
3. **Licensing** — permissive (MIT/BSD/Apache/PostgreSQL) preferred; source-available licences flagged.
4. **Security** — attack surface, history, ability to run with least privilege.
5. **Operational complexity** — extra services, memory, ops burden (important with 7.7 GB RAM).
6. **Cost** — licence and runtime cost.
7. **Learning value** — industry relevance for interviews.

Verdicts: **Adopt** (use), **Adopt-later** (use in a later phase), **Trial** (evaluate with a spike before committing), **Hold** (not now), **Reject**.

## 2. Backend

| Technology | Licence | Verdict | Rationale | Risks / notes |
|---|---|---|---|---|
| **Python 3.13** | PSF | Adopt | Ecosystem for data + AI; 3.13 chosen over the installed default 3.14 for wheel availability of scientific packages | Re-evaluate 3.14 once all pinned deps publish wheels |
| **FastAPI** | MIT | Adopt | Async, Pydantic-native, OpenAPI generation, SSE-friendly, widely used in AI backends | Keep business logic out of routers |
| **Pydantic v2** | MIT | Adopt | Validation of API I/O, config, LLM structured outputs, agent state | — |
| **pydantic-settings** | MIT | Adopt | Typed env configuration | — |
| **Uvicorn** | BSD-3 | Adopt | ASGI server | — |
| **structlog** | MIT/Apache-2.0 | Adopt | Structured JSON logging with processors (redaction) | Standard `logging` is the fallback |
| **uv** (env + lock) | MIT/Apache-2.0 | Adopt (D-02) | Fast, reproducible lock files, manages Python versions | Requires installation; alternative: `pip-tools` + venv |

## 3. Agent orchestration and LLM access

| Technology | Licence | Verdict | Rationale | Risks / notes |
|---|---|---|---|---|
| **LangGraph** | MIT | Adopt (Phase 5) | Explicit state graph, conditional edges, interrupts (human approval), Postgres checkpointer, streaming — maps directly to Part E requirements | Fast-moving API → pin version, wrap behind our own `agents` module; checkpointer package pinned with it |
| **LangChain** | MIT | Adopt-selectively | Only specific utilities (e.g. a document loader or text splitter) where they save real work | Avoid as backbone: heavy abstraction layers, harder to debug; prefer direct SDK calls |
| **OpenAI Agents SDK** | MIT | Hold (evaluated) | Clean primitives (agents, handoffs, guardrails, tracing); good for handoff-style conversational agents | Less suited to explicit, checkpointed, provider-neutral graph control; orchestration model overlaps LangGraph. Worth a learning comparison note in Phase 5 |
| **Official `openai` SDK** | Apache-2.0 | Adopt (Phase 4) | Structured outputs, tool calling, embeddings | — |
| **Official `google-genai` SDK** | Apache-2.0 | Adopt (Phase 4) | Gemini access, structured output | Behaviour differences in JSON schema support → normalise in our adapter |
| **Own thin provider adapter** | — | Adopt (D-07) | ~200 lines: `complete_structured(prompt, schema) -> Model`, usage/cost capture, retries, redaction. Teaches the concepts, no extra dependency | Must maintain model price table |
| **LiteLLM** | MIT (enterprise parts separate) | Hold | Unified API for 100+ providers; useful if many providers needed | Large dependency surface for two providers; past supply-chain/security advisories warrant caution |
| **Instructor** | MIT | Hold | Pydantic structured outputs + retries | Native structured output in both SDKs reduces the need |

## 4. Data processing and analytics

| Technology | Licence | Verdict | Rationale | Risks / notes |
|---|---|---|---|---|
| **pandas** | BSD-3 | Adopt | Industry standard; rich ecosystem; required by statsmodels/Plotly interop | Memory-hungry on big frames → push aggregation into SQL |
| **NumPy** | BSD-3 | Adopt | Numerics | — |
| **Polars** | MIT | Hold | Faster, lower memory | Second dataframe API adds cognitive load; revisit if profiling is slow |
| **DuckDB** | MIT | Trial (Phase 2) | Very fast file profiling/type sniffing in-process | Spike only if pandas profiling misses NFR-PERF-04 |
| **statsmodels** | BSD-3 | Adopt (Phase 7) | ETS, SARIMA(X), STL decomposition, statistical tests | Slower fitting; fine at our scale |
| **scikit-learn** | BSD-3 | Adopt (Phase 7) | Clustering (segmentation), IsolationForest, metrics | — |
| **Prophet** | MIT | Hold | Popular, handles holidays | Heavy dependency (Stan backend); statsmodels + baselines meet needs |
| **sqlglot** | MIT | Adopt (Phase 6) | SQL parser/AST for validation and transpilation; no DB needed | Parser edge cases → fuzz with corpus; DB role is the backstop |
| **openpyxl** | MIT | Adopt (Phase 2) | Read `.xlsx` | Reject `.xlsm`; `.xls` support optional |
| **charset-normalizer** | MIT | Adopt (Phase 2) | Encoding detection | — |
| **hypothesis** | MPL-2.0 | Adopt (tests) | Property-based tests for calculations | Test-only dependency |

## 5. Database

| Technology | Licence | Verdict | Rationale | Risks / notes |
|---|---|---|---|---|
| **PostgreSQL 16 or 17** | PostgreSQL | Adopt | Metadata, warehouse, queue, vectors; RLS; roles; mature managed offerings everywhere | Choose the major version supported by both the pgvector image and target managed services |
| **SQLAlchemy 2.x** | MIT | Adopt | Typed ORM + Core for dynamic warehouse SQL; async support | Use Core (not ORM) for dynamic warehouse tables |
| **psycopg 3** | LGPL-3.0 | Adopt | Modern driver, `COPY` support, async | LGPL is fine for use as an unmodified library dependency |
| **Alembic** | MIT | Adopt | Migrations for static schemas | Do not use for dynamic warehouse tables |
| **pgvector** | PostgreSQL | Adopt (Phase 8) | Vectors next to permissions/metadata, HNSW index, no extra service; justified by small document volumes and transactional consistency | If corpora grow to many millions of chunks, revisit dedicated vector DB |
| PostgreSQL job queue (own, `SKIP LOCKED`) | — | Adopt (D-06) | No Redis; transactional enqueue | Polling latency (≈1 s) acceptable; alternative library: `procrastinate` (MIT) |
| Celery + Redis | BSD / Redis licence | Reject (now) | Extra services; Redis 7.4+ licence changed (RSAL/SSPL; AGPL option added in 8.x) — Valkey (BSD) is the open alternative if ever needed | — |

## 6. Frontend and visualisation

| Technology | Licence | Verdict | Rationale | Risks / notes |
|---|---|---|---|---|
| **React + TypeScript + Vite** | MIT | Adopt (Phase 10) | Industry standard enterprise UI stack | Second language to learn — scheduled late on purpose |
| **TanStack Query** | MIT | Adopt (Phase 10) | Server-state caching | — |
| **Plotly** (Python for specs, `plotly.js` / `react-plotly.js` in UI) | MIT | Adopt (Phase 9) | Same chart spec rendered server-side (reports) and client-side (dashboards) | plotly.js bundle is large → lazy load |
| Kaleido | MIT | Trial (Phase 9) | Static chart images for PDF | Has had platform-specific install issues; alternative: HTML→PDF with embedded SVG |
| **Streamlit** | Apache-2.0 | Hold (D-10) | Quick internal validation UI | Throwaway code; FastAPI Swagger UI + CLI scripts cover early validation; decide based on preference |
| PDF: WeasyPrint | BSD-3 | Trial (Phase 9) | HTML/CSS → PDF | Needs GTK/Pango native libraries on Windows — run inside container |

## 7. Testing and quality

| Technology | Licence | Verdict |
|---|---|---|
| pytest, pytest-asyncio, pytest-cov | MIT | Adopt |
| httpx (API tests) | BSD-3 | Adopt |
| testcontainers-python or CI Postgres service | Apache-2.0 | Adopt (decide in Phase 2) |
| ruff | MIT | Adopt |
| mypy | MIT | Adopt (pyright as alternative) |
| import-linter | BSD-2 | Adopt (architecture boundaries) |
| pre-commit | MIT | Adopt |
| Playwright | Apache-2.0 | Adopt (Phase 10+) |
| locust or k6 | MIT / AGPL-3.0 (k6) | locust preferred (MIT, Python) |
| pip-audit, gitleaks, Bandit, Trivy | Apache-2.0 / MIT / Apache-2.0 / Apache-2.0 | Adopt (CI) |

## 8. Observability (D-08)

| Option | Licence | Fit | Ops cost | Verdict |
|---|---|---|---|---|
| **Langfuse Cloud (free/hobby tier)** | Core MIT | LLM traces, cost, prompt versions, eval datasets | None locally | **Recommended for dev** with synthetic data only |
| Langfuse self-hosted (v3) | Core MIT | Same | Requires PostgreSQL, ClickHouse, Redis/Valkey and S3-compatible storage — too heavy for 7.7 GB RAM locally | Option for production reference design |
| Arize Phoenix (self-host) | Elastic License 2.0 (source-available) | Good tracing + evals, lighter to run | Low | Alternative; licence is not OSI-approved |
| OpenTelemetry + own `llm_usage` table | Apache-2.0 | Generic traces; we already record usage/cost in DB | Low | **Adopt regardless** — vendor-neutral baseline; LLM-specific tool is an add-on |
| LangSmith | Commercial SaaS | Excellent LangGraph integration | — | Hold (vendor lock-in, cost) |

Recommendation: always instrument with OpenTelemetry + our own usage tables; add Langfuse Cloud as the LLM-trace UI in development. Never send real customer data to a third-party trace store without an explicit policy.

## 9. Infrastructure

| Technology | Verdict | Notes |
|---|---|---|
| Docker + Docker Compose | Adopt | Postgres from Phase 2; full stack in Phase 13 |
| GitHub Actions | Adopt | Requires a GitHub repository (D-14) |
| Cloud provider | Decide in Phase 13 (D-13) | Cloud Run / Azure Container Apps / ECS Fargate all viable |
| Kubernetes | Reject (for this project) | Operational overhead not justified at this scale; mention as scale-out path |
| Terraform | Adopt-later (C priority) | Infrastructure as code for the cloud deployment if time allows |

## 10. Dependency approval process (from Phase 1)

For every new runtime dependency: record purpose, licence, last release date, maintainer activity, known advisories (`pip-audit`), transitive dependency count and an alternative considered — as a one-line entry in `docs/architecture/dependencies.md`. Major dependencies require your approval before installation.
