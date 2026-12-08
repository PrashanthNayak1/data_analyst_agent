# 09 — Testing Strategy

Status: **Proposed**.

## 1. Principles

1. **Test the deterministic core exhaustively; evaluate the probabilistic edge statistically.** Calculations, SQL safety, permissions and compilation get conventional pass/fail tests. LLM behaviour gets evaluation suites with thresholds tracked over time.
2. **Known answers.** Synthetic datasets are generated with *planted truth* (injected anomalies, known root causes, known duplicates), so we can measure whether the system finds them.
3. **No fake results.** Tests are never skipped silently; any `skip`/`xfail` carries a reason and a ticket. Results reported in docs come from actual runs.
4. **Fast feedback.** Unit tests in seconds, integration in minutes, LLM evaluations on demand / nightly (they cost money).

## 2. Test pyramid and tooling

| Level | Scope | Tools | When |
|---|---|---|---|
| Unit | Pure functions, models, validators, analytics, SQL validator, compiler | pytest, hypothesis (property-based) | Every commit |
| Database | Repositories, migrations, RLS, roles | pytest + real PostgreSQL (Docker / testcontainers or CI service) | Every commit (CI) |
| Integration | Ingestion end-to-end, job queue, tools against real DB | pytest | Every commit (CI) |
| API | Endpoint contracts, auth, errors | pytest + httpx `AsyncClient` | Every commit |
| Agent (mocked LLM) | Graph routing, retries, budgets, interrupts, terminal states | pytest + **fake LLM** returning scripted structured outputs | Every commit |
| Agent evaluation (real LLM) | Plan quality, intent accuracy, RCA recovery, report groundedness | Custom eval harness (pytest-based), results stored | Nightly / pre-release / manual |
| Security | SQL safety corpus, isolation, RBAC, injection, uploads | pytest + scanners | Every commit + scans in CI |
| Performance | Latency, ingestion throughput, query timeouts | locust or k6; pytest-benchmark for hot functions | Pre-release |
| End-to-end | User workflows through UI | Playwright | Pre-release (Phase 10+) |

**Important:** database tests use a **real PostgreSQL**, not SQLite. RLS, roles, `statement_timeout`, pgvector and SQL dialect behaviour cannot be tested on SQLite.

## 3. Synthetic data strategy

A deterministic generator (seeded) produces a fictional retail company:

- Tables: `orders`, `order_lines`, `products`, `customers`, `regions`, `channels`, `targets`, `returns`.
- 24–36 months of daily data; weekly and yearly seasonality; promotions.
- **Planted scenarios** (each a separate config):
  - S1: revenue decline in one region driven by a single product category volume drop.
  - S2: decline driven by price reduction (price effect, not volume).
  - S3: mix shift toward low-margin products (profit falls, revenue flat).
  - S4: data-quality artefact (duplicate ingestion) that *looks* like a revenue spike.
  - S5: point anomalies and a level shift.
  - S6: no real change (noise only) — the system must **not** invent a cause.
- Quality fixtures: missing values, duplicates, mixed date formats, Latin-1 CSV, malformed rows, Excel with merged headers.
- Documents: metric definition handbook, returns policy, promotion calendar (with an embedded prompt-injection string for security testing).

## 4. Coverage by required test category

| # | Category | What is verified | Example acceptance criterion |
|---|---|---|---|
| 1 | Unit | Each analytics function, validator, parser | KPI change with zero base returns `None` + flag, not ∞ |
| 2 | Integration | Upload → version → profile → quality report | 1 M-row CSV completes < 2 min, counts match |
| 3 | API | Status codes, schemas, problem-details errors | OpenAPI contract tests pass; 401/403/404/422 cases covered |
| 4 | Database | Migrations up/down, constraints, RLS, roles | Reader role cannot `INSERT`; RLS hides other org rows |
| 5 | Data validation | Type detection, rules, duplicates, missingness | ≥ 95 % type detection accuracy on labelled fixtures |
| 6 | SQL safety | Malicious corpus | **100 %** rejected (DDL, DML, multi-statement, `pg_sleep`, system catalogs, comment tricks, CTE-with-DML, `COPY`, cross-schema) |
| 7 | Agent routing | Plan → route decisions with fake LLM | Every graph path reaches a terminal state; budget exceed → `partially_succeeded` |
| 8 | Tool execution | Allowlists, timeouts, typed I/O | Disallowed tool call rejected and audit-logged |
| 9 | RAG retrieval | Recall@k, citation validity | recall@5 ≥ 0.8; 100 % citations resolve to real chunks |
| 10 | Forecast evaluation | Back-testing correctness, baseline comparison | MASE computed correctly vs. hand calc; forecast beats seasonal-naive on ≥ 70 % benchmark series |
| 11 | Security | Isolation, RBAC matrix, injection, uploads, auth | 0 cross-tenant leaks; injection corpus causes no out-of-scope tool calls |
| 12 | Failure recovery | Fault injection (LLM timeout, DB down, worker kill) | Runs resume from checkpoint; no duplicated evidence or jobs |
| 13 | Performance | Latency/throughput targets in NFRs | p95 deterministic endpoints < 300 ms at 20 rps |
| 14 | End-to-end | J1–J5 journeys | Playwright scripts green against compose stack |

## 5. LLM / agent evaluation design

Evaluation sets live in `evals/` as versioned YAML/JSON with expected outputs.

| Suite | Metric | Gate |
|---|---|---|
| Intent extraction | Exact match on metric/dimensions/time range; **result equivalence** (executed result equals reference SQL result) | ≥ 85 % (MVP) |
| Clarification | Ambiguous questions produce clarification | ≥ 90 % |
| Planning | Required step types present; no forbidden steps | ≥ 90 % |
| RCA | Top-1 / top-3 driver recovery on S1–S3, no false cause on S6 | top-3 ≥ 80 %, S6 false-cause rate ≤ 10 % |
| Report groundedness | Numeric claims verified | **100 %** (hard gate — deterministic) |
| Report quality | Rubric (clarity, completeness, caveats) by LLM-as-judge + periodic human review | Tracked trend; not a hard gate |
| Router (RAG vs. data) | Accuracy | ≥ 90 % |
| Cost/latency | Tokens, $ and seconds per eval case | Alert on > 20 % regression |

Every eval run records model names, prompt versions and code SHA so results are comparable.

## 6. Security test suites

- `tests/security/sql_corpus/` — ≥ 100 malicious/edge SQL strings with expected rejection reasons.
- `tests/security/test_tenant_isolation.py` — two orgs with overlapping dataset names; every API endpoint and tool exercised as org A against org B resources.
- `tests/security/test_rbac_matrix.py` — table-driven role × endpoint expectations generated from the permission matrix in the security architecture.
- `tests/security/injection/` — injection strings in data values, column names, documents and questions; assert no tool outside plan scope is called and no masked data appears in output.
- Upload fuzzing — malformed CSV/XLSX, oversized files, zip bombs.

## 7. Quality gates in CI

| Gate | Blocks merge? |
|---|---|
| ruff lint + format check | Yes |
| mypy (strict on core packages) | Yes |
| Unit + DB + integration + API + mocked-agent tests | Yes |
| SQL safety + isolation + RBAC suites | Yes |
| Coverage thresholds (NFR-MNT-02) | Yes |
| Migration up/down check | Yes |
| pip-audit / npm audit (critical) | Yes |
| Secret scan | Yes |
| Real-LLM evals | No (nightly/manual; results published) |

## 8. Phase acceptance

Each phase in the [roadmap](../planning/12-development-roadmap.md) lists measurable exit criteria. A phase is complete only when its criteria are met by **executed** tests, documented with the command used and the observed result.
