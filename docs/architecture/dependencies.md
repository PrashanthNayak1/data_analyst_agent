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

## Change notes

- **2026-12-08 — `httpx` replaced by `httpx2` (dev only).** The installed Starlette version deprecates `httpx` for `TestClient` and prefers `httpx2` (see `starlette/testclient.py`). Because pytest treats warnings as errors, the deprecation failed the test run. We switched to the supported package instead of suppressing the warning. Runtime code is unaffected.

## Tools (not project dependencies)

| Tool | How installed | Notes |
|---|---|---|
| uv 0.13.13 | `py -3.13 -m pip install --user uv` (winget was unavailable in the agent shell) | Lives in `%APPDATA%\Python\Python313\Scripts`, not on PATH by default |
| pip-audit | Run on demand via `uvx pip-audit` | No known vulnerabilities on 2026-12-08 |
| gitleaks | Docker image in CI | Secret scanning |
