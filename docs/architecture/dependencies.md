# Dependency Log

Every dependency, why it exists, its licence and what was considered instead. Exact versions live in `uv.lock` (committed). Versions below are those locked on 2026-12-08.

## Runtime

| Package | Locked version | Licence | Purpose | Alternative considered |
|---|---|---|---|---|
| fastapi | 0.165.2 | MIT | HTTP API framework, OpenAPI docs | Flask (no async/validation built in), Litestar (smaller ecosystem) |
| starlette | 1.10.0 (via FastAPI) | BSD-3 | ASGI toolkit under FastAPI | — |
| uvicorn | 0.56.0 | BSD-3 | ASGI server | Hypercorn |
| pydantic | 2.14.4 | MIT | Data validation and typed models | attrs + cattrs, dataclasses |
| pydantic-settings | 2.16.4 | MIT | Typed configuration from environment | python-decouple, dynaconf |
| structlog | 26.1.0 | MIT / Apache-2.0 | Structured JSON logging, context variables, redaction | stdlib `logging` + python-json-logger |
| sqlalchemy | 2.1.10 | MIT | ORM + Core SQL toolkit, connection pooling (Phase 2a, D-18) | raw psycopg; Peewee |
| psycopg (+ psycopg-binary) | 3.3.9 | LGPL-3.0 (used unmodified as a library) | PostgreSQL driver; COPY support for bulk loads | psycopg2 (legacy); asyncpg (async-only, D-19) |
| alembic | 1.20.1 | MIT | Schema migrations for the `app` schema | hand-written SQL scripts; Flyway |
| mako, markupsafe, tzdata | (transitive) | MIT / BSD-3 / Apache-2.0 | Alembic templates; psycopg time zones on Windows | — |
| openpyxl (+ et-xmlfile) | 3.1.5 (2.0.0) | MIT | Read `.xlsx` workbooks in streaming read-only mode (Phase 2b) | pandas.read_excel (loads the whole sheet into memory); python-calamine (Rust, fewer options for sheet state) |
| charset-normalizer | 3.5.3 | MIT | Guess the encoding of non-UTF-8 CSV files | chardet (LGPL, slower); cchardet (unmaintained) |
| python-multipart | 0.0.34 | Apache-2.0 | Multipart form parsing for FastAPI file uploads | — (FastAPI's required choice) |
| openai | 2.54.0 | Apache-2.0 | Official OpenAI SDK: chat completions with strict structured outputs, typed errors (Phase 4, D-16). Its own retries are off; `LLMClient` retries so every attempt is recorded | Raw httpx calls (we would re-implement error types and request models); LiteLLM (large, many providers we do not use) |
| httpx, httpcore, certifi, distro, jiter, sniffio, tqdm | 0.29.0, 1.0.9, 2026.11.20, 1.9.0, 0.19.0, 1.3.1, 4.70.1 (via openai) | BSD-3, BSD-3, MPL-2.0, Apache-2.0, MIT, MIT/Apache-2.0, MPL-2.0/MIT | HTTP client and helpers of the OpenAI SDK | — |
| sqlglot | 30.38.0 | MIT | Parse metric expressions into an AST so they can be allowlisted node by node and rewritten safely (Phase 3b, D-23) | Hand-written expression parser (more code to secure); pglast (PostgreSQL-only C extension, no rewriting helpers) |

## Development only

| Package | Locked version | Licence | Purpose |
|---|---|---|---|
| pytest | 9.2.0 | MIT | Test runner |
| pytest-cov | 7.1.0 | MIT | Coverage measurement and threshold |
| httpx2 | 2.18.1 | BSD-3 | HTTP client used by Starlette's `TestClient` |
| ruff | 0.17.6 | MIT | Linter and formatter |
| mypy | 2.4.1 | MIT | Static type checking (strict) |
| import-linter | 2.17 | BSD-2 | Enforces module boundaries |
| pre-commit | 4.7.0 | MIT | Runs checks before each commit |
| types-openpyxl | 3.1.5.20261204 | Apache-2.0 | Type stubs so mypy can check openpyxl usage |
| pandas (+ numpy, python-dateutil) | 3.1.2 (2.5.5, 4.0.0) | BSD-3 / BSD-3 / Apache-2.0 + BSD | **Test oracle only**: computes profile statistics independently of our SQL (FR-DQ-01) | Hand-written expected values (would not be independent) |
| hypothesis (+ sortedcontainers) | 6.170.33 (2.4.0) | MPL-2.0 (Apache-2.0) | **Test only**: property-based tests of the KPI, period and segment functions (Phase 3c, D-29) | Hand-picked examples only (misses edge cases such as sign changes and leap days) |

## Change notes

- **2026-12-08 — Phase 4: openai added** (D-16), pinned to `>=2.54,<3`. The SDK's own retries are disabled (`max_retries=0`) so `LLMClient` controls back-off and writes one `llm_usage` row per attempt. certifi and tqdm are MPL-2.0 (file-level copyleft), used unmodified as libraries. `pip-audit` (all groups): no known vulnerabilities.

- **2026-12-08 — Phase 2a database dependencies added** (D-18): sqlalchemy, psycopg[binary], alembic. `pip-audit`: no known vulnerabilities. pandas, numpy, openpyxl, charset-normalizer and python-multipart are deferred to 2b/2c, when first used.

- **2026-12-08 — Phase 2c: pandas added as a dev-only dependency** (narrower than D-18, which approved it as a runtime dependency). Profiling runs in SQL, so production code does not need pandas. mypy ignores pandas' missing type stubs rather than adding `pandas-stubs`. `pip-audit` (runtime set): no known vulnerabilities.

- **2026-12-08 — Phase 3c: hypothesis added as a dev-only dependency** (D-29), pinned to `>=6.170,<6.171`. MPL-2.0 is a file-level copyleft licence; it is used only to run tests and never shipped. A shared profile (`tests/conftest.py`) makes runs derandomised (the same examples everywhere) with no per-example deadline. `pip-audit` (all groups): no known vulnerabilities.

- **2026-12-08 — Phase 3b: sqlglot added** (D-23), pinned to `>=30.38,<30.39`. sqlglot changes its AST classes between minor releases (30.x renamed the base class to `exp.Expr`), and the allowlist names those classes, so every upgrade must be a reviewed change with the expression tests re-run. Pure Python, no transitive dependencies. `pip-audit` (all groups): no known vulnerabilities.

- **2026-12-08 — Phase 2b ingestion dependencies added:** openpyxl, charset-normalizer, python-multipart; dev: types-openpyxl. `pip-audit`: no known vulnerabilities. pandas/numpy are still **not** added. Ingestion streams rows with the standard-library `csv` module, which keeps memory constant. pandas is reconsidered for profiling and analytics (2c / Phase 7).

- **2026-12-08 — `httpx` replaced by `httpx2` (dev only).** The installed Starlette version deprecates `httpx` for `TestClient` and prefers `httpx2` (see `starlette/testclient.py`). Because pytest treats warnings as errors, the deprecation failed the test run. We switched to the supported package instead of suppressing the warning. Runtime code is unaffected.

## Tools (not project dependencies)

| Tool | How installed | Notes |
|---|---|---|
| uv 0.13.13 | `py -3.13 -m pip install --user uv` (winget was unavailable in the agent shell) | Lives in `%APPDATA%\Python\Python313\Scripts`, not on PATH by default |
| pip-audit | Run on demand via `uvx pip-audit` | No known vulnerabilities on 2026-12-08 |
| gitleaks | Docker image in CI | Secret scanning |
