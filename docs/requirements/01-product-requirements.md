# 01 — Product Requirements Document (PRD)

| Field | Value |
|---|---|
| Product (working name) | **Insight Engine** — Enterprise AI Business Intelligence Platform |
| Status | Draft — awaiting approval |
| Owner | Project lead (you) |
| Related | [02 Functional](02-functional-requirements.md), [03 Non-functional](03-non-functional-requirements.md) |

## 1. Problem statement

Business teams sit on data in spreadsheets, operational databases and SaaS APIs, but turning a question such as *"Why did revenue fall in Q3?"* into an answer requires an analyst to:

1. find the right data and check that it is trustworthy,
2. write and validate queries,
3. compute KPIs, compare periods and break results down by product, region and customer,
4. investigate drivers and anomalies,
5. forecast, and
6. write a report that executives will believe.

This takes days, is hard to reproduce and is frequently wrong in subtle ways (wrong metric definition, duplicated rows, unfiltered test data).

Generic LLM chatbots make it *faster* but *less trustworthy*: they invent numbers, misread schemas and cannot show their working.

## 2. Product vision

> An analyst-grade AI system that answers business questions with **real queries and deterministic calculations**, explains *why* metrics moved, forecasts what comes next, and produces **evidence-backed reports** where every number can be traced to the data and the computation that produced it.

### Core principle: "LLM plans and explains; code computes."

| The LLM may | The LLM must not |
|---|---|
| Interpret the user's question | Perform arithmetic that appears in results |
| Map the question to defined metrics and dimensions | Execute SQL that has not passed validation |
| Choose which analytical tools to run (within an allowlist) | Invent numbers, dates, entities or sources |
| Summarise verified results in natural language | Bypass permissions or row limits |
| Suggest hypotheses for root-cause analysis | Present a hypothesis as a verified finding |

## 3. Target users (personas)

| Persona | Goals | Key needs |
|---|---|---|
| **Business executive** (e.g. VP Sales) | Understand performance quickly, make decisions | Executive summary, clear drivers, confidence levels, downloadable report |
| **Business analyst** | Answer ad-hoc questions faster, investigate | Natural-language query, drill-down, see SQL and data, export |
| **Data steward / data engineer** | Keep data trustworthy and governed | Ingestion, quality reports, catalog, metric definitions, lineage, permissions |
| **Organisation administrator** | Run the platform safely | User management, roles, dataset access, audit log, usage and cost |
| **Platform engineer** (operates the system) | Reliability and cost control | Health checks, logs, traces, error monitoring, configuration |

## 4. Key user journeys

### J1 — Connect and trust data
Data steward uploads `sales_2026.xlsx` → system discovers schema, detects types, profiles columns, flags 312 duplicate rows and 4% missing `region` → steward reviews the quality report, accepts the dataset, assigns an owner and grants the *Sales Analysts* group read access.

### J2 — Ask a simple question
Analyst asks *"What was total revenue last quarter by region?"* → system maps *revenue* to the approved metric definition, builds a validated query, runs it read-only with a timeout and row limit, and returns a table, chart, the SQL used and the metric definition.

### J3 — Investigate a decline (flagship journey)
Executive asks the multi-part request from the project brief (six-month analysis, explain decline, responsible products/regions, profitability, three-month forecast, executive report). The system:

1. Builds an explicit **analysis plan** and shows it.
2. Checks data quality for the relevant period.
3. Computes KPIs and period-over-period changes.
4. Decomposes the change by product, region, channel (contribution analysis).
5. Tests driver hypotheses (price vs. volume vs. mix effects) and anomaly periods.
6. Forecasts three months with a stated accuracy from back-testing.
7. Generates an executive report where each claim links to an evidence record.

### J4 — Ask about definitions and policy
User asks *"How do we define active customer?"* → answered from uploaded documentation via RAG, with citations. If the user then asks *"How many active customers did we have in May?"*, the number comes from a structured query, not from documents.

### J5 — Govern and audit
Administrator reviews who ran which queries on which datasets, the LLM cost per user this month, and revokes a user's access to the *Payroll* dataset.

## 5. Scope

### In scope (product, delivered progressively by phase)
- Ingestion from CSV/Excel uploads, PostgreSQL sources and REST APIs.
- Profiling, quality checks, dataset versioning, catalog, metric definitions, semantic layer, lineage.
- Natural-language analytics with controlled query generation.
- Descriptive analytics, KPI tracking, trends, segmentation, anomaly detection, root-cause analysis, forecasting with accuracy evaluation.
- RAG over business documents with citations.
- Dashboards, charts, executive reports (Markdown/HTML/PDF), evidence references.
- Multi-tenant organisations, authentication, RBAC, dataset permissions, audit, rate limits, cost tracking.
- Containerised deployment and CI/CD.

### Explicitly out of scope (for this project)
- Writing back to source systems (the platform is **read-only** towards customer data sources).
- Real-time streaming analytics (minute-level latency is acceptable).
- A general-purpose code-execution sandbox for agents.
- Building our own LLM or fine-tuning models.
- Billing/payments for a commercial SaaS.
- Petabyte-scale warehousing (target: datasets up to ~10 million rows per table in the reference deployment).

## 6. Success metrics (product level)

| Metric | Target (reference deployment, synthetic benchmark) |
|---|---|
| Numeric claims in generated reports traceable to an evidence record | **100 %** (enforced by validation, not aspiration) |
| Correct answers on the NL-analytics evaluation set (result-equivalence) | ≥ 85 % at MVP, ≥ 90 % at Phase 12 |
| Root-cause agent recovers injected ground-truth drivers in synthetic data | ≥ 80 % of scenarios identify the top driver |
| Forecast beats a seasonal-naive baseline (MASE < 1) on benchmark series | ≥ 70 % of series |
| Unsafe SQL attempts blocked by the SQL safety test suite | **100 %** |
| Cross-tenant data access in security tests | **0** incidents |
| Median time for a simple question (J2) | < 8 s end-to-end |

## 7. Assumptions

1. Data sources are tabular; business data has a time column for trend/forecast features.
2. LLM access is through hosted APIs (OpenAI and/or Gemini); data sent to them is minimised (see security architecture).
3. Development and demonstration use **synthetic** data with deliberately injected anomalies and known root causes, so analytical correctness can be measured.
4. One developer (you) with AI assistance; scope is phased accordingly.

## 8. Open product questions

Tracked in the [decision register](../architecture/decision-register.md). The most product-relevant ones: report output formats (D-12), and whether an early Streamlit validation UI is wanted (D-10).
