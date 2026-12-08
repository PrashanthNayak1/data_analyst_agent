# Phase 0 — Requirements and Architecture: Learning Notes

## 1. Concepts learned

### 1.1 Functional vs. non-functional requirements
- **Functional requirement (FR):** *what* the system does. "Upload a CSV and get a quality report."
- **Non-functional requirement (NFR):** *how well* it does it. "A 1 M-row CSV is profiled in under 2 minutes."
- A good requirement is **testable**. "The system should be fast" is not testable; "p95 latency < 300 ms at 20 requests/second" is.
- In AI systems, the most important NFR is often **correctness/trustworthiness**, which we turned into a testable property: *every number in output is linked to an evidence record*.

### 1.2 Deterministic workflows vs. agents
- A **workflow** follows code-defined steps. Predictable, cheap, easy to test.
- An **agent** lets an LLM decide the next step from options. Flexible but probabilistic, slower, costlier, harder to test.
- Rule we adopted: *start deterministic; add agency only where language understanding or open-ended judgement is needed.* Of our 8 planned "agents", only 3 truly need agency.

### 1.3 "LLM plans and explains; code computes"
LLMs are good at language and bad at reliable arithmetic and exact recall. So the LLM chooses *which* metric and *which* analysis; SQL and Python compute the numbers; the LLM then writes prose that references the computed numbers by placeholder (`{{ev:E12.revenue_change_pct}}`), and a validator checks every number.

### 1.4 Semantic layer
A **semantic layer** stores business definitions ("Net Revenue = sum(line_amount) − returns, excluding test orders") once, so every query uses the same definition. Instead of asking the LLM to write SQL, we ask it to fill a small structured form (`QueryIntent`: metric, dimensions, filters, time range); our compiler turns that into SQL. This is called **semantic-first text-to-SQL**.

### 1.5 Defence in depth
Never rely on one safety layer. For SQL: restricted schema context → structured intent → AST validation → parameterisation → read-only DB role → timeouts and row limits → audit log. If one layer fails, the next one still protects the data.

### 1.6 Multi-tenancy
One platform, many organisations ("tenants"). Options:
| Model | Isolation | Ops cost |
|---|---|---|
| Shared tables + `org_id` column | Weakest (one missing `WHERE` = leak) | Lowest |
| Schema per tenant | Strong (DB permissions separate tenants) | Medium |
| Database per tenant | Strongest | Highest |
We chose `org_id` + Row-Level Security for metadata and schema-per-tenant for business data.

### 1.7 Architecture documentation tools
- **C4 model:** Context → Containers → Components → Code; zoom levels for diagrams.
- **ADR (Architecture Decision Record):** short document — context, decision, consequences. Captures *why*, which code cannot.
- **STRIDE:** threat-modelling checklist — Spoofing, Tampering, Repudiation, Information disclosure, Denial of service, Elevation of privilege.

### 1.8 Modular monolith
One deployable codebase with strict internal module boundaries. Gives most of the design benefits of microservices without network calls, distributed failures and multiple deployments. Modules can be extracted later if needed.

## 2. Technologies discussed (not yet installed)
FastAPI, Pydantic, LangGraph, PostgreSQL + pgvector, SQLAlchemy, Alembic, sqlglot, pandas, statsmodels, Plotly, React/TypeScript, Docker, GitHub Actions, OpenTelemetry, Langfuse. See [technology evaluation](../planning/10-technology-evaluation.md).

## 3. Architecture decisions made (approved 2026-12-08)
See the [decision register](../architecture/decision-register.md). Most important: D-01 modular monolith, D-03 LangGraph with deterministic-first rule, D-04 semantic-first NL→SQL, D-05 tenancy model, D-06 PostgreSQL job queue.

## 4. Common mistakes this design avoids
| Mistake | Consequence | Our prevention |
|---|---|---|
| Letting the LLM write and run SQL directly | Data leaks, wrong answers, destructive queries | Semantic-first + layered validation |
| Adding multi-agent complexity everywhere | Slow, expensive, untestable | Deterministic-first rule |
| Adding tenancy later | Rewrite of every table and query | `org_id` + schemas from Phase 2 |
| Testing with SQLite instead of PostgreSQL | Tests pass, production fails | Real Postgres in tests |
| Trusting LLM-as-judge for numbers | Silent numeric errors | Deterministic claim verification |

## 5. How to explain this project in 60 seconds (practise saying it)
> "It's an AI business-intelligence platform where the LLM never computes numbers. Users ask questions in plain English; an LLM maps the question to governed metric definitions in a semantic layer; our compiler generates SQL, which passes AST validation and runs under a read-only, per-tenant database role with timeouts. Every result becomes an evidence record, and generated reports can only reference numbers through those records, which a validator checks. LangGraph orchestrates the multi-step investigations — planning, root-cause analysis, forecasting — with budgets, checkpoints and human approval gates. I used agents only where language judgement was needed; everything else is deterministic and unit-tested."

## 6. Interview preparation notes
- Be ready to draw: context diagram, container diagram, the NL-question sequence diagram.
- Be ready to justify three rejections: microservices, pure text-to-SQL, a separate vector database.
- Know the difference between authentication (who you are) and authorisation (what you can do).

## 7. Knowledge check (answer before reading answers)

Questions:
1. Why is "the system must be accurate" a weak requirement, and how did we rewrite accuracy as something testable?
2. What is the difference between an agent and a workflow node, and which of our planned agents are actually deterministic?
3. In semantic-first text-to-SQL, what does the LLM output, and why is that safer than SQL?
4. Why do we store business data in a schema per organisation instead of one shared table with an `org_id` column?
5. Name three layers that would still stop a `DROP TABLE` if the SQL validator had a bug.

Practical exercise:
> Pick one functional requirement from `docs/requirements/02-functional-requirements.md` (e.g. FR-DQ-03 duplicate detection). Write three concrete test cases for it in plain English: one normal case, one edge case and one failure case — each with input data and the exact expected output.

Expected learning outcome: you can turn a requirement into verifiable tests and explain why the architecture separates probabilistic and deterministic responsibilities.

*Answers will be added here after you respond.*
