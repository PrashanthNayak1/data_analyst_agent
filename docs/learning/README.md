# Learning Roadmap

This folder is your personal engineering notebook for the project. Each phase adds a `phase-NN-*.md` file with: concepts learned, technologies used, code patterns, architecture decisions, common errors and fixes, and interview preparation notes.

## How each phase teaches

1. **Concept** — what we build and why a company needs it.
2. **Architecture** — where it fits, data in/out, alternatives rejected.
3. **Implementation walkthrough** — classes, functions, data flow, error handling.
4. **Hands-on** — exact commands, expected output, troubleshooting.
5. **Testing** — what the tests prove.
6. **Knowledge check** — 3–5 interview questions + one practical exercise. You answer first; answers follow.
7. **Notes** — recorded here.

## Skills map by phase

| Phase | You will learn | Interview topics you can defend afterwards |
|---|---|---|
| 0 | Requirements engineering, NFRs, C4 diagrams, ADRs, threat modelling basics, deterministic-vs-agentic design | "Walk me through the architecture"; "Why not just let the LLM write SQL?" |
| 1 | Python packaging (`pyproject.toml`, src layout), uv & lock files, virtual environments, FastAPI basics, Pydantic settings, structured logging, exception hierarchies, pytest, ruff, mypy, pre-commit, Git workflow, CI basics | Reproducible builds; dependency pinning; 12-factor config |
| 2 | PostgreSQL fundamentals, SQLAlchemy Core vs ORM, Alembic migrations, transactions & unit of work, DB roles & least privilege, multi-tenancy patterns, `COPY` bulk loading, data profiling, data quality dimensions, idempotent jobs, `SKIP LOCKED` queues | Tenancy models trade-offs; migration safety; idempotency |
| 3 | Semantic layers & metric stores, query compilation, data lineage, PII classification, evidence/provenance, KPI maths edge cases, property-based testing | "How do you make metrics consistent across teams?" |
| 4 | LLM APIs, tokens & cost, structured outputs, tool/function calling, provider abstraction, retries/back-off, prompt versioning, tracing, mocking LLMs in tests | "How do you test non-deterministic systems?" |
| 5 | Text-to-SQL risks, SQL ASTs (sqlglot), defence in depth, parameterisation, query timeouts, audit logging, evaluation by result equivalence | "How do you stop prompt injection turning into SQL injection?" |
| 6 | LangGraph: state, nodes, edges, conditional routing, reducers, checkpointing, interrupts (human-in-the-loop), budgets, failure recovery | "When should you use multi-agent systems — and when not?" |
| 7 | Time-series basics, decomposition (STL), anomaly detection, variance/contribution & price-volume-mix analysis, forecasting (ETS/SARIMA, baselines), back-testing, forecast metrics (MAE, MAPE, MASE), correlation vs causation | "How do you know your forecast is any good?" |
| 8 | Embeddings, chunking strategies, vector indexes (HNSW), hybrid search, re-ranking, citations, retrieval evaluation (recall@k), RAG vs. structured queries | "When is RAG the wrong tool?" |
| 9 | Chart grammar, Plotly specs, report generation with grounded claims, HTML→PDF | Grounded generation; claim verification |
| 10 | React, TypeScript, Vite, API clients, server state, SSE streaming, accessibility, Playwright | Frontend–backend contracts |
| 11 | OAuth2/OIDC concepts, JWT, password hashing (Argon2id), RBAC vs ABAC, RLS, rate limiting, OWASP Top 10 & OWASP LLM Top 10, secrets management, audit trails | Security design reviews |
| 12 | Observability (logs, metrics, traces), OpenTelemetry, LLM evals, LLM-as-judge limits, fault injection, load testing | SLOs; eval-driven development |
| 13 | Dockerfiles (multi-stage), Compose, GitHub Actions, container registries, cloud deployment, zero-downtime migrations | CI/CD design; deployment strategies |
| 14 | Technical writing, presenting architecture, portfolio storytelling | System design interview rehearsal |

## Files

- [Phase 0 — Requirements and architecture](phase-00-requirements-and-architecture.md)
- [Phase 1 — Engineering foundation](phase-01-engineering-foundation.md)
- [Phase 2a — Database foundation](phase-02a-database-foundation.md)
- [Phase 2b — Ingestion pipeline](phase-02b-ingestion-pipeline.md)
- [Phase 2c — Profiling and data quality](phase-02c-profiling-and-quality.md)
- [Phase 3a — Catalog and governance](phase-03a-catalog-and-governance.md)
- [Phase 3b — Semantic layer and safe execution](phase-03b-semantic-layer.md)
- [Phase 3c — Analytical tools and evidence](phase-03c-tools-and-evidence.md)
- [Phase 4 — LLM layer and retrieval agent](phase-04-llm-layer.md)
