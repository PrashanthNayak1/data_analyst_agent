# 03 — Non-Functional Requirements (NFRs)

Non-functional requirements describe **how well** the system must behave. Each one has a measurable target so it can be tested; targets apply to the *reference deployment* (single API + worker + PostgreSQL on a modest VM, synthetic data up to ~10 M rows) unless stated otherwise.

## NFR-COR — Correctness and trustworthiness (highest priority)

| ID | Requirement | Target / verification |
|---|---|---|
| NFR-COR-01 | No LLM-generated numbers in outputs | Every number in an answer/report is rendered from an evidence record; a validator rejects narratives containing unmatched numeric tokens |
| NFR-COR-02 | Deterministic analytics | Same inputs + same dataset version + same config ⇒ identical numeric outputs (seeded randomness, stable sort orders) |
| NFR-COR-03 | Reproducibility | Each analysis run stores dataset versions, metric definition versions, SQL, parameters, code version (git SHA), model names and prompts, so it can be re-executed |
| NFR-COR-04 | Explicit uncertainty | Forecasts include intervals and back-test accuracy; RCA findings include a confidence level and the evidence behind it |
| NFR-COR-05 | Honest failure | When data is missing or insufficient, the system says so rather than guessing (tested with negative cases) |

## NFR-SEC — Security and privacy

| ID | Requirement | Target / verification |
|---|---|---|
| NFR-SEC-01 | Tenant isolation | 0 cross-organisation reads in the isolation test suite; enforced in application **and** database (row-level security / per-tenant schemas) |
| NFR-SEC-02 | Least privilege for analytical execution | Analytical queries run under a read-only DB role with no access to app metadata tables |
| NFR-SEC-03 | Secrets | No secrets in code, logs or Git; connector credentials encrypted at rest; secret scanning in CI |
| NFR-SEC-04 | Data minimisation towards LLM providers | Only schema metadata, metric definitions and aggregated/limited results are sent; PII columns never sent raw; configurable per org |
| NFR-SEC-05 | Prompt-injection resilience | Injection test corpus (in data values, documents, questions) cannot change tool permissions, exfiltrate data or alter executed SQL beyond validated scope |
| NFR-SEC-06 | Transport security | TLS in all deployed environments; secure cookies/headers |
| NFR-SEC-07 | Dependency hygiene | `pip-audit`/`npm audit` and container scan in CI; no known critical CVEs at release |
| NFR-SEC-08 | Auditability | Security-relevant events and every executed query are audit-logged; audit records are append-only |

## NFR-PERF — Performance and scalability

| ID | Requirement | Target |
|---|---|---|
| NFR-PERF-01 | Simple NL question (J2) latency | p50 < 8 s, p95 < 20 s (dominated by LLM latency) |
| NFR-PERF-02 | Deterministic API endpoints (catalog, metadata) | p95 < 300 ms |
| NFR-PERF-03 | Flagship investigation (J3) | < 3 min end-to-end; progress streamed to the user |
| NFR-PERF-04 | Ingestion throughput | 1 M-row CSV ingested and profiled in < 2 min |
| NFR-PERF-05 | Query guardrails | Default statement timeout 30 s; default row limit 10 000 rows returned to the app, 200 rows max sent to LLM context |
| NFR-PERF-06 | Horizontal scalability | API and workers are stateless; state lives in PostgreSQL ⇒ more replicas can be added without code change |

## NFR-REL — Reliability and resilience

| ID | Requirement | Target |
|---|---|---|
| NFR-REL-01 | Bounded agent execution | Every run ends in a terminal state (`succeeded`, `partially_succeeded`, `failed`, `cancelled`, `awaiting_approval`) within its budget |
| NFR-REL-02 | Retries | External calls (LLM, REST, DB connect) retried with exponential back-off + jitter, max 3 by default; non-idempotent operations are never blindly retried |
| NFR-REL-03 | Idempotency | Ingestion jobs and run steps keyed by idempotency keys; re-delivery does not duplicate data |
| NFR-REL-04 | Graceful degradation | If the LLM provider fails, deterministic features (catalog, dashboards, saved queries) keep working; configured fallback provider used for LLM features |
| NFR-REL-05 | Checkpoint recovery | A killed worker resumes a run from its last checkpoint |
| NFR-REL-06 | Availability (reference deployment) | 99.5 % monthly for the API (portfolio-grade target, not a contractual SLA) |

## NFR-OBS — Observability and cost

| ID | Requirement | Target |
|---|---|---|
| NFR-OBS-01 | Structured JSON logs with correlation/run IDs | 100 % of requests and runs |
| NFR-OBS-02 | Traces for agent runs (spans per node/tool/LLM call) | Viewable for every run |
| NFR-OBS-03 | Metrics: request rate, errors, latency, queue depth, LLM tokens & cost | Exposed and dashboarded |
| NFR-OBS-04 | Cost control | Per-run and per-org monthly budgets; hard stop when exceeded |

## NFR-MNT — Maintainability

| ID | Requirement | Target |
|---|---|---|
| NFR-MNT-01 | Code quality gates | `ruff` lint + format, type checking (`mypy --strict` on core packages), all in CI |
| NFR-MNT-02 | Test coverage | ≥ 85 % line coverage on `analytics`, `semantic`, `sql_safety` packages; ≥ 70 % overall |
| NFR-MNT-03 | Modular boundaries | Domain/analytics code does not import web framework or LLM SDKs (checked by import-linter or equivalent) |
| NFR-MNT-04 | Reproducible builds | Locked dependencies (lock file committed); container images built from the lock file |
| NFR-MNT-05 | Database migrations | All metadata schema changes via Alembic; migrations tested up and down in CI |
| NFR-MNT-06 | Documentation | Each phase updates architecture docs, ADRs and learning notes |
| NFR-MNT-07 | API stability | Versioned API (`/api/v1`); breaking changes require a new version |

## NFR-USE — Usability and accessibility

| ID | Requirement | Target |
|---|---|---|
| NFR-USE-01 | Transparency | Every answer shows interpretation, data used and calculation method |
| NFR-USE-02 | Progress feedback | Long runs stream step progress (Server-Sent Events) |
| NFR-USE-03 | Accessibility | Frontend meets WCAG 2.1 AA for core flows (keyboard navigation, contrast, chart alt text/data tables) |

## NFR-CMP — Compliance-readiness

The project does not claim certification, but is designed to be *ready* for common enterprise expectations: data retention configuration, data deletion per organisation (right to erasure), audit trails, data residency configuration for LLM provider endpoints, and a documented data-processing inventory of what is sent to third parties.
