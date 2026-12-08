# Phase 3 Proposal — Semantic Layer, Catalog and Analytical Tools

Status: **Approved** (2026-12-08), with D-23 to D-29 as recommended. Progress: 3a **approved** 2026-12-08 (PR #1, notes: ../learning/phase-03a-catalog-and-governance.md); 3b **approved** 2026-12-08 (notes: ../learning/phase-03b-semantic-layer.md); 3c **approved** 2026-12-08 (notes: ../learning/phase-03c-tools-and-evidence.md). The semantic-model and query API endpoints moved from 3b's scope to 3c (with the tools that use them); the Postgres connector (D-26) moves to its own 3d.

## 1. Current state (inspected 2026-12-08)

- Phase 2 is complete and green in CI. In place:
  - uploads, versioned typed warehouse tables (`wh_<org>.ds_*_v<n>` plus a friendly view);
  - per-org NOLOGIN reader roles;
  - profiles, quality reports and certification;
  - a PostgreSQL job queue and worker.
- `semantic/`, `analytics/`, `catalog/` and `sql_safety/` are still empty placeholders.
- **Nothing can run an analytical query yet.** The reader roles exist, but no login role can act as them. `ie_app` has no warehouse access, by design.
- Every org member can see every dataset in the org. Per-dataset permissions (FR-CAT-06) don't exist yet.
- Columns have `is_pii` and `sensitivity` fields, but nothing sets or enforces them.
- Deferred to this phase by earlier decisions:
  - referential-integrity quality rules;
  - steward correction of detected semantic types;
  - fiscal calendars (open question in the database design).

## 2. What Phase 3 builds and why

Phase 4 lets an LLM *choose* what to compute. Phase 3 builds the deterministic machinery it will choose from:

- **definitions:** what "Net Revenue" means;
- **a compiler:** turns a typed request into exactly one SQL query;
- **safe execution:** read-only, tenant-scoped and audited;
- **analytical tools:** KPIs, comparisons, rankings;
- **evidence:** every number is recorded with how it was produced.

This is the foundation of the approved "semantic-first" design (ADR 0004): the LLM never writes SQL on the main path.

## 3. Sub-milestones (each ends with tests, notes and a knowledge check)

### 3a — Catalog and governance
- **Catalog search** (FR-CAT-01) by name, description, tag or column name. Results show owner, freshness, quality score and certification. Uses PostgreSQL full-text search plus trigram similarity (`pg_trgm`, already in the Postgres image).
- **Editable dataset metadata:** description, tags, owner. Stewards can also edit columns: description, semantic type override, and classification as public, internal, sensitive or PII.
- **PII detection** (FR-CAT-04), as suggestions a steward confirms:
  - patterns in profiled values (email, phone, card numbers that pass the Luhn checksum, IBAN);
  - name hints (`email`, `phone`, `ssn`, `dob`…).
- **Per-dataset permissions** (FR-CAT-06): owner, editor or reader, enforced in every dataset read and query. Admins see everything. A dataset without explicit grants keeps today's org-wide visibility, so nothing breaks.
- **Lineage edges** (FR-CAT-05): a generic graph of source → dataset version → metric version → evidence. Later phases add analysis run → report.
- **Source health** (FR-CAT-07, should-have): last successful sync and failure count per data source.
- **Referential rule** (deferred from 2c): "values of column X must exist in dataset Y column Z".

### 3b — Semantic layer, compiler and safe execution
- **Semantic model** per org:
  - **entities** — a dataset with its primary key and time column;
  - **allowlisted joins** — keys and cardinality are declared, never guessed;
  - **dimensions**;
  - **metrics** — versioned, with name, synonyms, unit, format and owner, so old results stay reproducible (FR-CAT-02/03).
- **Metric expression language:** a restricted SQL-expression subset, parsed and allowlisted with **sqlglot** (D-23). Allowed: aggregates (`sum`, `count`, `count distinct`, `avg`, `min`, `max`), arithmetic, `CASE`, `COALESCE`/`NULLIF`, and the entity's own columns. Ratio metrics are built from other metrics (`net_revenue / orders`).
- **`QueryIntent`** (typed): metrics, dimensions, filters (with operators), time range, time grain, sort, limit. The **compiler** turns it into one parameterised `SELECT`:
  - fixed join paths only;
  - only many-to-one joins from a fact entity, so totals cannot be silently multiplied (the "fan-out" trap — see §7);
  - values always passed as parameters.
- **Time:** grains are day, week, month, quarter and year. Relative ranges ("last quarter", "year to date") are resolved by an injectable clock. Each org can set its **fiscal-year start month** (D-27).
- **Safe execution** (D-24):
  - a new login role `ie_query` runs every analytical query as `SET LOCAL ROLE ie_reader_<org>` inside a read-only transaction;
  - statement timeout and row cap apply;
  - PII columns are masked for roles without permission.
- **Query audit log** (`query_audit`): intent, SQL hash and text, parameters, dataset versions, rows, duration, status. Every run is logged, including rejected ones.

### 3c — Analytical tools and evidence
- **Evidence records** (D-25): append-only. Each stores inputs (dataset versions, metric versions, parameters), method (SQL hash, or function plus code version), outputs and a result hash. **Every tool call writes one**, which is a roadmap exit criterion.
- **Tools** (pure Python on query results, with no LLM and no pandas at runtime):
  - descriptive statistics (FR-ANL-01);
  - KPI value with period-over-period and year-over-year change. Edge cases are explicit: zero base, missing period, sign change (FR-ANL-02).
  - comparisons between segments;
  - ranking, top/bottom N and Pareto / 80-20 (FR-ANL-04).
- **API:** semantic model CRUD, `POST /api/v1/queries` (intent → result + evidence), `POST /api/v1/tools/{name}`, evidence lookup and lineage lookup.

**Out of Phase 3:**
- LLM anything (Phase 4).
- The free-form SQL fallback and its validator (Phase 5). `sqlglot` is introduced now only for metric expressions.
- The REST connector (should-have; recommend deferring — D-28).

## 4. Exit criteria (roadmap and requirements, measured by executed tests)

| Criterion | Target |
|---|---|
| Compiler correctness | ≥ 30 intent cases whose results equal hand-written SQL on synthetic data, plus SQL snapshot tests |
| Determinism | The same intent and metric version always give the same SQL text and hash |
| KPI functions | Property-tested (hypothesis), plus hand-computed fixtures: zero base, missing periods, sign changes |
| Evidence | 100 % of tool calls and queries write exactly one evidence record (tested by a wrapper check) |
| Read-only execution | A write attempted through the query path fails **in the database**, even when the compiler is bypassed in a test |
| Tenant isolation | Org A's query role cannot read org B's schema (database error), nor B's metrics or datasets via the API |
| Dataset permissions | Users without a grant get 404 and the dataset is absent from catalog and semantic context |
| PII | Masked in query results for roles without permission; detection finds planted PII columns in synthetic data |
| Fan-out | A join that would multiply rows is rejected at model-definition time |
| Postgres connector | Snapshot of an external table becomes a dataset version; credentials stored only encrypted; disallowed hosts rejected |
| Coverage / CI | ≥ 85 % on `semantic`, `analytics`, `catalog`; all suites green in CI |

## 5. Decisions requiring approval

| ID | Decision | Recommendation | Alternatives |
|---|---|---|---|
| D-23 | Metric expression language and parser | Restricted SQL-expression subset parsed and allowlisted with **sqlglot 30.x** (MIT). Phase 5 reuses it for the SQL validator | Own small parser (more code, less proven); adopting Cube / dbt MetricFlow (extra services, less to learn and control) |
| D-24 | How analytical queries run as the org's reader role | New login role **`ie_query`**, a NOINHERIT member of each `ie_reader_<org>` (granted by `ie_ingest` at provisioning). Each query runs `SET LOCAL ROLE` in a read-only transaction with timeout and row cap. The compiler emits only a single `SELECT`, and Phase 5's validator will also block `RESET ROLE`/`SET` | One login role per org (password sprawl); querying as `ie_ingest` (owner of every org's tables — no isolation) |
| D-25 | Evidence and query audit before analysis runs exist (Phase 6) | Create `evidence_records` and `query_audit` now, with nullable `run_id` and a `context` field (API call, tool, job). Phase 6 links them to runs | Wait for Phase 6 (breaks the "every tool call writes evidence" exit criterion) |
| D-26 | PostgreSQL connector (FR-ING, roadmap Phase 3) | **Snapshot import**: read-only query of a chosen table or view, loaded through the existing pipeline as a new dataset version, re-run on demand. Credentials encrypted with **cryptography (Fernet)**, key from `IE_ENCRYPTION_KEY`. Hosts must match an allowlist (`IE_CONNECTOR_ALLOWED_HOSTS`) against SSRF. Read-only transaction, timeout and row cap | Live federated queries (no versioning or quality gate; external load); deferring the connector to Phase 11 |
| D-27 | Fiscal calendar | One org setting, `fiscal_year_start_month` (default 1), supporting fiscal quarter and year grains. No full fiscal-calendar table (4-4-5 weeks etc.) until there is a real need | `fiscal_calendars` table now |
| D-28 | REST connector (should-have) | **Defer** to after the MVP checkpoint: it needs per-API mapping and adds SSRF surface; uploads and Postgres cover the MVP journeys | Build a generic JSON connector now |
| D-29 | New dependencies | Runtime: **sqlglot 30.38.x** (MIT), **cryptography 51.x** (Apache-2.0/BSD; only if D-26 is approved). Dev: **hypothesis 6.170.x** (MPL-2.0, test-only). Versions checked on PyPI 2026-12-08 for Python 3.13 support; pinned in `uv.lock` and audited when added | No property testing (weaker KPI guarantees) |

## 6. Things you will need to do
1. Approve or adjust D-23 to D-29.
2. If D-26 is approved: generate an encryption key once, when I give you the command, and put it in your `.env`. It's a secret: it never goes in git, and I won't put it in any file for you.
3. Apply one infrastructure change script to your existing Postgres volume, to create `ie_query` with its password. I'll provide it, as for 2b.
4. Not needed for Phase 3, but needed before Phase 4: **D-16, OpenAI, Gemini or both?** Decided 2026-12-08: OpenAI only.

## 7. Risks for this phase

| Risk | Mitigation |
|---|---|
| **Fan-out double counting.** Joining orders to order lines multiplies order-level revenue | Joins declare cardinality. The compiler only walks many-to-one paths from the metric's entity; a model with an unsafe path is rejected when it is defined. Tested with a planted fan-out case |
| Injection through metric expressions or filters | sqlglot AST allowlist (no subqueries, no functions outside the list, no other tables); filter values always bound as parameters; identifiers quoted |
| `SET ROLE` misuse | `SET LOCAL` inside a read-only transaction; `ie_query` has no privileges of its own (NOINHERIT); a test proves that writes and cross-tenant reads fail in the database |
| Connector SSRF and credential leaks | Host allowlist; encrypted secrets that never appear in logs or responses (redaction test); read-only remote session; size caps |
| Metric definition drift | Versioned metrics; evidence stores the metric version, so old results remain explainable |
| Phase size | Three sub-milestones with separate reviews (3a → 3b → 3c). The connector could move into its own 3d if 3b runs long |
