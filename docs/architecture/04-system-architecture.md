# 04 — System Architecture

Status: **Proposed** (awaiting approval). Decisions referenced as `D-xx` are in the [decision register](decision-register.md).

## 1. Architectural style: a modular monolith plus a worker

**Proposal (D-01):** one Python codebase deployed as **two process types** that share the same code and database:

| Process | Responsibility |
|---|---|
| `api` (FastAPI) | HTTP API, authentication, validation, short synchronous requests, streaming progress (SSE) |
| `worker` | Long-running jobs: ingestion, profiling, agent runs, forecasting, report rendering, document embedding |

Plus **PostgreSQL** (with pgvector) and a **React frontend**.

### Why not microservices?
Microservices solve organisational scaling problems (many teams deploying independently). We have one developer, one domain and 7.7 GB of RAM. Microservices would add network failure modes, distributed transactions, service discovery and multiple deployments without a benefit. A modular monolith keeps **strict internal module boundaries** so any module could be extracted later if a real need appears.

### Why a separate worker?
Agent runs can take minutes. HTTP requests should not. Keeping long work out of the API process means the API stays responsive, a crash in a long job does not take down the API, and workers can be scaled independently.

## 2. Context diagram (C4 level 1)

```mermaid
flowchart LR
    U[Business users<br/>executives, analysts, stewards, admins] -->|HTTPS| P[Insight Engine]
    P -->|read-only SQL| EXTDB[(Customer PostgreSQL<br/>databases)]
    P -->|HTTPS| EXTAPI[Customer REST APIs]
    P -->|HTTPS, minimised data| LLM[LLM providers<br/>OpenAI / Gemini]
    P -->|traces| OBS[Tracing / monitoring]
    FILES[CSV / Excel / documents] -->|upload| P
```

## 3. Container diagram (C4 level 2)

```mermaid
flowchart TB
    subgraph Client
        FE[React + TypeScript SPA]
    end
    subgraph Platform
        API[FastAPI API process]
        WK[Worker process<br/>jobs + LangGraph runs]
        subgraph PG[(PostgreSQL 16+ with pgvector)]
            APP[app schema<br/>metadata, users, runs, audit]
            WH[warehouse schemas<br/>one per organisation]
            VEC[knowledge schema<br/>chunks + embeddings]
        end
        OBJ[(Object storage<br/>raw uploads, reports<br/>local disk in dev, S3-compatible in cloud)]
    end
    FE -->|REST + SSE| API
    API -->|enqueue job| PG
    WK -->|claim job| PG
    API --> APP
    WK --> APP
    WK -->|read-only role| WH
    WK -->|ingestion role| WH
    WK --> VEC
    API --> OBJ
    WK --> OBJ
    WK -->|LLM gateway| LLMP[LLM providers]
    WK -->|connectors| EXT[External DBs / APIs]
```

Notes:
- **Job queue in PostgreSQL** (D-06): jobs are rows claimed with `SELECT ... FOR UPDATE SKIP LOCKED`. Avoids running Redis/RabbitMQ on a RAM-limited machine; transactional enqueue (job created in the same transaction as the record that needs it) is a real advantage.
- **Object storage** keeps raw files and generated reports outside the database; an interface hides whether it is local disk or S3.

## 4. Internal module structure (C4 level 3)

Proposed Python package layout (created in Phase 1, filled progressively):

```
src/insight_engine/
├── core/            # config, logging, errors, ids, clock, security primitives (no business logic)
├── domain/          # pure Pydantic models & enums shared across modules (Dataset, Metric, Evidence, ...)
├── persistence/     # SQLAlchemy models, repositories, unit of work, Alembic migrations
├── ingestion/       # file parsers, DB/REST connectors, type detection, loaders, versioning
├── quality/         # profiling, validation rules, duplicate/missing analysis, quality reports
├── catalog/         # catalog search, ownership, lineage, source health
├── semantic/        # semantic model, metric definitions, deterministic query compiler
├── sql_safety/      # SQL parsing, validation, policy, safe executor (timeouts, limits, audit)
├── analytics/       # KPI, trends, decomposition, segmentation, anomaly, forecasting, evaluation
├── knowledge/       # document parsing, chunking, embeddings, hybrid retrieval, citations
├── llm/             # provider abstraction, structured output, token/cost accounting, prompt registry
├── agents/          # agent definitions, tools registry, LangGraph graphs, state, policies
├── reporting/       # chart spec builder, report assembly, evidence rendering, exporters
├── jobs/            # job queue, worker loop, scheduling, idempotency
├── iam/             # authN, authZ (RBAC + dataset ACL), tenancy context, audit events
└── api/             # FastAPI routers, request/response schemas, dependencies, middleware
```

### Dependency rules (enforced by tests in CI, NFR-MNT-03)

```mermaid
flowchart TD
    api --> agents & iam & catalog & ingestion & reporting & jobs
    agents --> llm & analytics & semantic & sql_safety & knowledge & quality & reporting
    semantic --> sql_safety
    analytics --> domain
    quality --> domain
    ingestion --> persistence
    persistence --> domain
    llm --> core
    domain --> core
```

Key rules:
1. `analytics`, `semantic`, `quality`, `sql_safety` **never import** `llm`, `agents` or `api`. They are deterministic and testable without an LLM or web server.
2. `agents` depends on capabilities through **tool interfaces**, not on database sessions directly.
3. Only `persistence` knows SQLAlchemy models; other modules use repositories returning domain models.

This is *dependency inversion applied where it pays*: the parts that must be trustworthy (calculations, SQL safety) have no dependency on the parts that are probabilistic (LLM).

## 5. Component responsibilities

| Component | Responsibility | Inputs | Outputs | Deterministic? |
|---|---|---|---|---|
| API gateway (FastAPI) | Routing, authN, request validation, rate limits, SSE streaming | HTTP requests | JSON / SSE | Yes |
| IAM | Identify user, resolve org, roles, dataset ACLs; produce a `SecurityContext` | Token | `SecurityContext` | Yes |
| Ingestion | Parse/connect, detect types, load into warehouse, create dataset version | File / connection config | `DatasetVersion` + warehouse table | Yes |
| Quality | Profile, validate, detect duplicates/missingness, score | Dataset version | `QualityReport` | Yes |
| Catalog | Metadata search, ownership, lineage, source health | Queries | Catalog entries, lineage graph | Yes |
| Semantic layer | Define metrics/dimensions; **compile** a `QueryIntent` to SQL | `QueryIntent` | Parameterised SQL + bound params | Yes |
| SQL safety | Parse, validate against policy, execute read-only with limits, audit | SQL + params + `SecurityContext` | `QueryResult` + `EvidenceRecord` | Yes |
| Analytics | KPIs, comparisons, decomposition, anomalies, forecasts, accuracy | DataFrames from query results | Typed result models + evidence | Yes (seeded) |
| Knowledge (RAG) | Ingest documents, chunk, embed, hybrid retrieve, cite | Documents / question | Ranked chunks with citations | Mostly (embeddings from provider) |
| LLM gateway | Provider abstraction, structured output validation, retries, token/cost tracking, redaction | Prompt + output schema | Validated Pydantic object | No (probabilistic) — always validated |
| Agents (LangGraph) | Plan, route, call tools, recover from failures, request approvals | User request + context | `AnalysisResult` with evidence | Control flow deterministic; LLM nodes validated |
| Reporting | Chart specs, report assembly, numeric-claim verification, export | Findings + evidence | Plotly JSON, Markdown/HTML/PDF | Yes (narrative text from LLM is verified) |
| Jobs | Queue, retries, idempotency, scheduling | Job records | State transitions | Yes |
| Frontend | Chat-style analysis, dashboards, catalog, admin | API | UI | — |

## 6. Key data flows

### 6.1 Ingestion flow (Phase 2)

```mermaid
sequenceDiagram
    participant FE as Frontend
    participant API
    participant OBJ as Object store
    participant Q as Job queue (PG)
    participant WK as Worker
    participant WH as Warehouse schema
    participant APP as App metadata
    FE->>API: POST /datasets/uploads (file)
    API->>API: validate size, type, permissions
    API->>OBJ: store raw file (checksum)
    API->>Q: enqueue ingest job (idempotency key = checksum+dataset)
    API-->>FE: 202 Accepted {job_id}
    WK->>Q: claim job
    WK->>OBJ: read file
    WK->>WK: detect encoding/delimiter/types
    WK->>WH: create versioned table, bulk load (COPY)
    WK->>APP: DatasetVersion, columns, schema snapshot
    WK->>WK: profile + validate
    WK->>APP: QualityReport
    WK->>Q: mark job succeeded
    FE->>API: GET /jobs/{id} (or SSE) → status
```

### 6.2 Natural-language question flow (Phase 6) — semantic-first

```mermaid
sequenceDiagram
    participant User
    participant AG as Agent graph
    participant LLM as LLM gateway
    participant SEM as Semantic compiler
    participant SAFE as SQL safety
    participant WH as Warehouse (read-only role)
    User->>AG: "Revenue last quarter by region?"
    AG->>AG: build schema context (only permitted datasets/columns, no raw PII)
    AG->>LLM: question + semantic catalog → QueryIntent (structured output)
    LLM-->>AG: {metric: net_revenue, dims:[region], time: last_quarter}
    AG->>AG: validate intent (known metric? permitted? resolvable time?)
    AG->>SEM: compile intent
    SEM-->>AG: SQL + params (deterministic)
    AG->>SAFE: validate + execute
    SAFE->>WH: SET statement_timeout; SELECT ... LIMIT
    WH-->>SAFE: rows
    SAFE-->>AG: QueryResult + EvidenceRecord (sql hash, dataset versions, row count, result hash)
    AG->>AG: deterministic checks (empty? truncated? magnitude sanity)
    AG->>LLM: summarise using evidence placeholders only
    AG->>AG: verify narrative: every number ↔ evidence
    AG-->>User: answer + table + chart + "how calculated"
```

### 6.3 Evidence model — how "every finding is traceable" is enforced

Every deterministic computation emits an **`EvidenceRecord`**:

```
EvidenceRecord
  id, run_id, kind (query | calculation | forecast | anomaly | retrieval)
  inputs: dataset_version_ids, metric_definition_versions, parameters
  method: sql_hash + sql_text | function name + code version
  outputs: named values (e.g. revenue_q3 = 1_204_330.12), result_hash
  created_at
```

The narrative LLM never writes raw numbers. It writes references such as `{{ev:E12.revenue_change_pct}}`. The **reporting** module renders those references from evidence, then a validator scans the final text: any number not produced from an evidence reference is a validation failure (the paragraph is regenerated or the run fails gracefully). This makes NFR-COR-01 a *testable property* instead of a hope.

## 7. Cross-cutting concerns

| Concern | Approach |
|---|---|
| Configuration | `pydantic-settings`; environment variables; validated at startup; `.env` only for local dev and never committed |
| Logging | Structured JSON logs (`structlog` proposed), correlation ID per request, run ID per agent run; secrets & PII redaction processor |
| Errors | Domain exception hierarchy (`InsightError` → `ValidationError`, `PermissionDenied`, `DataQualityError`, `QueryRejected`, `ProviderError`, ...) mapped centrally to RFC 9457 problem-details responses |
| Transactions | Unit-of-work per request/job step; job enqueue in same transaction as triggering write |
| Time | Injected clock; all timestamps UTC; business time zones configured per org (important for "last quarter") |
| IDs | UUIDv7 (time-ordered) for primary keys |
| API versioning | `/api/v1` prefix; OpenAPI schema generated and checked into CI artifacts |

## 8. Alternatives considered

| Option | Why not (for now) |
|---|---|
| Microservices | Operational complexity with no team-scaling benefit (see §1) |
| Separate analytical engine (DuckDB, ClickHouse) | Extra moving part. PostgreSQL handles ~10 M-row aggregates acceptably. DuckDB remains a strong candidate for file-based analysis if profiling performance becomes a problem (revisit in Phase 2/7) |
| Redis + Celery for jobs | Extra service and RAM; PostgreSQL queue is sufficient at our scale and transactional |
| Separate vector DB (Qdrant, Pinecone, Weaviate) | pgvector keeps vectors next to permissions and metadata in one transactional store; document volumes are small |
| Pure LLM text-to-SQL | Unreliable and unsafe as the primary path; semantic-first compilation is deterministic and governable (see agent architecture) |
