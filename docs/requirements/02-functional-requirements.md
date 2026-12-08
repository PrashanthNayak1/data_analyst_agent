# 02 — Functional Requirements

Each requirement has an ID, a priority and the phase where it is planned.

- **Priority:** `M` = must (MVP), `S` = should, `C` = could.
- **Phase:** see the [development roadmap](../planning/12-development-roadmap.md).
- Acceptance criteria are written so they can become tests.

## FR-ING — Data ingestion and integration

| ID | Requirement | Pri | Phase | Acceptance criteria |
|---|---|---|---|---|
| FR-ING-01 | Upload CSV files (UTF-8, UTF-8-BOM, Latin-1; `,` `;` `\t` delimiters) | M | 2 | Delimiter and encoding auto-detected on the test corpus; malformed rows reported with line numbers, never silently dropped |
| FR-ING-02 | Upload Excel `.xlsx` (choose sheet, detect header row) | M | 2 | Multi-sheet workbook lists sheets; merged/blank header rows handled or rejected with a clear message |
| FR-ING-03 | Connect to an external PostgreSQL database with read-only credentials | M | 2 | Connection test succeeds/fails with a specific reason; credentials stored encrypted; no write statements possible |
| FR-ING-04 | Ingest from a REST API (JSON, pagination, auth header, rate-limit aware) | S | 2 | Paginated test API fully ingested; HTTP 429 handled with back-off; schema of nested JSON flattened per configuration |
| FR-ING-05 | Schema discovery: tables, columns, keys, inferred relationships | M | 2 | For the synthetic sales DB, all tables/columns/PK/FK are listed correctly |
| FR-ING-06 | Data type detection (integer, decimal, currency, date/datetime, boolean, category, free text, ID) | M | 2 | ≥ 95 % correct on a labelled type-detection fixture set |
| FR-ING-07 | Size limits and file validation (extension, MIME, max size, zip-bomb protection) | M | 2 | Oversized/mismatched files rejected before parsing |
| FR-ING-08 | Dataset versioning: every load creates an immutable version with checksum, row count and schema snapshot | M | 2 | Re-uploading identical content is detected (same checksum); analyses record the version they used |
| FR-ING-09 | Incremental ingestion for database/API sources using a watermark column | S | 2/7 | Second run loads only new/changed rows; idempotent on re-run |
| FR-ING-10 | Background processing of large loads with progress and status | M | 2 | API returns a job id immediately; status endpoint reports progress and final outcome |

## FR-DQ — Profiling and data quality

| ID | Requirement | Pri | Phase | Acceptance criteria |
|---|---|---|---|---|
| FR-DQ-01 | Column profiling: count, nulls, distinct, min/max, mean/median/stddev, top values, histogram | M | 2 | Values equal those computed independently in the test with pandas |
| FR-DQ-02 | Missing-value analysis per column and per time period | M | 2 | Injected missingness in fixtures reported exactly |
| FR-DQ-03 | Duplicate detection (exact and on a declared business key) | M | 2 | Injected duplicates detected with counts and examples |
| FR-DQ-04 | Validation rules (not-null, range, allowed values, regex, referential, freshness) configurable per dataset | M | 2 | Rule violations stored with counts and sample row identifiers |
| FR-DQ-05 | Data quality report per dataset version with an overall score and blocking/non-blocking issues | M | 2 | Report generated for every version; blocking issues prevent "certified" status |
| FR-DQ-06 | Outlier flags at profiling time (IQR / robust z-score) | S | 2 | Injected outliers flagged |
| FR-DQ-07 | Quality checks run automatically before analysis on the slice being analysed | M | 4 | Analysis output includes a quality section; severe issues are surfaced as caveats |

## FR-CAT — Catalog, semantic layer, governance

| ID | Requirement | Pri | Phase | Acceptance criteria |
|---|---|---|---|---|
| FR-CAT-01 | Data catalog: searchable list of datasets with description, owner, tags, freshness, quality score | M | 3 | Search by name/tag/column returns expected datasets |
| FR-CAT-02 | Business metric definitions (name, description, formula, grain, filters, unit, owner, synonyms) | M | 3 | Metric "Net Revenue" compiles to the same SQL every time; changes are versioned |
| FR-CAT-03 | Semantic layer: entities, dimensions, measures, joins, time grains | M | 3 | A metric+dimension+filter request compiles to correct SQL verified against hand-written queries |
| FR-CAT-04 | Column classification (PII, sensitive, public) | M | 3 | PII columns are never sent to the LLM as raw values; masked in results for roles without permission |
| FR-CAT-05 | Data lineage: source → dataset version → metric → analysis → report | S | 3 | For any report claim, lineage view lists the source versions used |
| FR-CAT-06 | Dataset ownership and access permissions (owner, readers, editors) | M | 3/11 | Users without access get 403 and the dataset is invisible to their agents |
| FR-CAT-07 | Data source health monitoring (last successful sync, failure count, latency) | S | 3 | Health endpoint reports source status; failures raise alerts in the UI |

## FR-NLQ — Natural-language analytics and controlled text-to-SQL

| ID | Requirement | Pri | Phase | Acceptance criteria |
|---|---|---|---|---|
| FR-NLQ-01 | Accept natural-language business questions in a conversation | M | 6 | Follow-up questions resolve references ("and by region?") |
| FR-NLQ-02 | **Semantic-first** query generation: LLM produces a typed query intent (metrics, dimensions, filters, time range) that is compiled deterministically to SQL | M | 6 | ≥ 85 % result-equivalence on the evaluation set |
| FR-NLQ-03 | Constrained SQL fallback for questions outside the semantic layer, parsed and validated before execution | S | 6 | All SQL safety tests pass (see testing strategy §5) |
| FR-NLQ-04 | SQL validation: single `SELECT` statement only, allowlisted tables/columns, no DDL/DML, no dangerous functions, enforced `LIMIT` | M | 6 | 100 % of the malicious SQL corpus is rejected |
| FR-NLQ-05 | Execution under a read-only database role with statement timeout and row limit | M | 6 | Writes fail at the database level even if validation is bypassed in tests |
| FR-NLQ-06 | Parameterised values (no string interpolation of user values) | M | 6 | Injection payloads in filter values are treated as literals |
| FR-NLQ-07 | Permission enforcement: only datasets/columns the user may read are visible in schema context and executable | M | 6/11 | Cross-dataset and cross-tenant attempts rejected |
| FR-NLQ-08 | Result validation (empty results, suspicious magnitudes, unit sanity, row-limit truncation notice) | M | 6 | Truncated results are labelled; empty results produce an explanation, not an invented answer |
| FR-NLQ-09 | Show the user the interpretation, the SQL and the metric definitions used | M | 6 | Every answer has an expandable "how this was calculated" section |
| FR-NLQ-10 | Clarifying questions when the request is ambiguous (e.g. "revenue" with two candidate metrics) | S | 6 | Ambiguity test cases produce a clarification rather than a guess |
| FR-NLQ-11 | Query audit log (user, question, generated intent, SQL, dataset versions, duration, rows, status) | M | 6 | Every executed query has exactly one audit record |

## FR-ANL — Analytics

| ID | Requirement | Pri | Phase | Acceptance criteria |
|---|---|---|---|---|
| FR-ANL-01 | Descriptive statistics and EDA summaries | M | 3 | Matches reference calculations |
| FR-ANL-02 | KPI calculation with period-over-period and year-over-year comparisons | M | 3 | Unit-tested against hand-computed fixtures, including edge cases (zero base, missing periods) |
| FR-ANL-03 | Trend analysis (rolling averages, growth rates, seasonality decomposition) | M | 7 | Known synthetic trends/seasonality recovered |
| FR-ANL-04 | Product and region performance analysis, ranking, Pareto | M | 3 | Correct rankings on fixtures |
| FR-ANL-05 | Contribution / variance decomposition (which segments explain a change; price/volume/mix) | M | 7 | Decomposition sums exactly to the total change |
| FR-ANL-06 | Customer segmentation (RFM, optionally k-means) | S | 7 | Segments reproducible with fixed seed |
| FR-ANL-07 | Anomaly detection on time series (STL residual + robust z-score; configurable sensitivity) | M | 7 | Injected anomalies detected with precision/recall ≥ 0.8 on benchmark |
| FR-ANL-08 | Root-cause investigation combining decomposition, anomaly and correlated-change evidence with confidence levels | M | 7 | Recovers the injected driver in ≥ 80 % of synthetic scenarios |
| FR-ANL-09 | Time-series forecasting with prediction intervals | M | 7 | Produces point forecast + 80/95 % intervals |
| FR-ANL-10 | Forecast accuracy evaluation via rolling-origin back-testing (MAE, MAPE/sMAPE, MASE) vs. naive baselines | M | 7 | Accuracy is shown with every forecast |
| FR-ANL-11 | Recommendations derived from verified findings, labelled as recommendations | S | 9 | Each recommendation references ≥ 1 finding |

## FR-AGT — Agentic orchestration

| ID | Requirement | Pri | Phase | Acceptance criteria |
|---|---|---|---|---|
| FR-AGT-01 | Supervisor produces a typed, inspectable analysis plan | M | 5 | Plan validates against schema; invalid plans are repaired or rejected |
| FR-AGT-02 | Specialist agents/nodes with typed inputs/outputs and allowlisted tools | M | 4/5 | Tool calls outside an agent's allowlist are rejected and logged |
| FR-AGT-03 | Conditional routing, retries with limits, timeouts, failure recovery | M | 5 | Fault-injection tests reach a defined terminal state |
| FR-AGT-04 | Checkpointing to resume interrupted runs | S | 5 | Killed worker resumes from last checkpoint without duplicate side effects |
| FR-AGT-05 | Human approval for consequential actions (see agent architecture §8) | M | 5 | Run pauses at approval gates and resumes after decision |
| FR-AGT-06 | Execution trace per run (steps, tools, inputs/outputs, tokens, cost, timings) | M | 5/12 | Trace viewable for every run |
| FR-AGT-07 | Per-run budgets (tokens, cost, wall time, tool calls) | M | 5 | Exceeding a budget stops the run gracefully with partial results |

## FR-RAG — Business knowledge

| ID | Requirement | Pri | Phase | Acceptance criteria |
|---|---|---|---|---|
| FR-RAG-01 | Upload PDF, DOCX, Markdown, TXT business documents | M | 8 | Text extracted; failures reported |
| FR-RAG-02 | Chunking with metadata (document, section, page), embeddings, vector + keyword retrieval | M | 8 | Retrieval recall@5 ≥ 0.8 on the labelled question set |
| FR-RAG-03 | Answers cite sources (document, page/section) | M | 8 | Every RAG answer contains ≥ 1 valid citation or says it does not know |
| FR-RAG-04 | Routing: definition/policy questions → RAG; numeric questions → structured data | M | 8 | Router test set accuracy ≥ 90 % |
| FR-RAG-05 | Document permissions follow dataset-style access control | M | 8/11 | Users cannot retrieve chunks from documents they cannot access |

## FR-VIS — Visualisation and reporting

| ID | Requirement | Pri | Phase | Acceptance criteria |
|---|---|---|---|---|
| FR-VIS-01 | Charts chosen deterministically from result shape (time series → line, categories → bar, etc.) as Plotly specs | M | 9 | Chart spec validated; renders in frontend |
| FR-VIS-02 | KPI cards, trend, comparison, forecast (with intervals) and anomaly-marker charts | M | 9 | Visual regression snapshots |
| FR-VIS-03 | Interactive dashboards (saved questions/tiles) | S | 10 | User can save and reload a dashboard |
| FR-VIS-04 | Executive report generation (summary, findings, drivers, forecast, recommendations, caveats, appendix of evidence) | M | 9 | Every numeric token in the report resolves to an evidence record |
| FR-VIS-05 | Download reports as Markdown/HTML and PDF | M | 9 | Files generated and openable |

## FR-ADM — Enterprise application

| ID | Requirement | Pri | Phase | Acceptance criteria |
|---|---|---|---|---|
| FR-ADM-01 | Authentication (login, logout, token refresh, password policy) | M | 11 (skeleton earlier) | Security tests pass |
| FR-ADM-02 | Roles: Org Admin, Data Steward, Analyst, Viewer | M | 11 | Permission matrix tests pass |
| FR-ADM-03 | Organisation-level isolation of all data and metadata | M | 2 (model) / 11 (hardening) | Cross-tenant test suite: 0 leaks |
| FR-ADM-04 | User and group management | M | 11 | CRUD + invite flow |
| FR-ADM-05 | Audit log of security-relevant events (login, permission change, data access, export) | M | 11 | Append-only; tamper-evident hash chain (S) |
| FR-ADM-06 | Rate limiting per user and per organisation | M | 11 | 429 returned above limit |
| FR-ADM-07 | Usage and LLM cost tracking per user/org/run, with budgets | M | 5/12 | Dashboard totals equal sum of usage records |
| FR-ADM-08 | Error monitoring and health endpoints | M | 1/12 | `/health/live`, `/health/ready`; errors captured with correlation id |
| FR-ADM-09 | Configuration management (environment-based, validated at startup) | M | 1 | App refuses to start with invalid config |
