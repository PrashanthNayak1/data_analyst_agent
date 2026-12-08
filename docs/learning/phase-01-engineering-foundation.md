# Phase 1 — Engineering Foundation: Learning Notes

## 1. What we built and why a company needs it

A skeleton with no business features. It provides:

- reproducible environments,
- validated configuration,
- structured logs,
- consistent errors,
- health checks,
- automated quality gates.

Real teams build this first because every later feature depends on it. If you add it afterwards, you have to rewrite code that was built without it.

## 2. Concepts

### 2.1 Reproducible builds: `pyproject.toml` + `uv.lock`
- `pyproject.toml` declares **what we need**, as ranges such as `fastapi>=0.165.2`.
- `uv.lock` records **exactly what was installed**, including the version and hash of every transitive dependency.
- `uv sync` makes `.venv` match the lock file exactly, so your machine, CI and production all run identical code.
- `.python-version` pins the interpreter to 3.13. uv may download its own patch release (this project's `.venv` uses 3.13.7).

### 2.2 The `src/` layout
The code lives in `src/insight_engine/`, not at the repository root. Tests therefore import the **installed** package, the same way production does, and cannot accidentally import files just because they happen to be in the current folder.

### 2.3 12-factor configuration (`core/config.py`)
- Settings come from environment variables with the `IE_` prefix.
- **Pydantic-settings** converts each value to its declared type and validates it.
- `load_settings()` turns Pydantic's detailed error into one `ConfigurationError` that names the variable, for example `IE_API_PORT: Input should be a valid integer`.
- `server.run()` loads settings **before** starting uvicorn. If they are invalid, it prints the message and exits with code 1. This is "fail fast".
- `frozen=True` makes settings immutable, so no code can change them at runtime.
- `@lru_cache` on `get_settings()` means the environment is read once per process.

### 2.4 Structured logging (`core/logging.py`)
- **structlog** builds every log line as a dictionary and renders it as JSON.
- **Context variables**: the middleware binds `request_id` once, and every log line written during that request includes it automatically.
- **Processor pipeline**: each log line passes through a list of functions. Ours are: merge context → add level → add logger name → add UTC timestamp → **redact secrets** → render.
- `redact_sensitive` masks any key containing `password`, `token`, `api_key` and similar words, at any nesting depth. This matters because sooner or later someone will log a config object.

### 2.5 Centralised error handling (`core/errors.py`, `api/errors.py`)
- **One exception family**: every expected failure is a subclass of `InsightError`.
- Each error carries a stable `code`, a `public_message` that is safe to show users, and a `detail` that only goes to the logs.
- **Separation of concerns**: `core` knows nothing about HTTP. The `api` layer maps error classes to status codes using `STATUS_BY_ERROR`. `status_for` walks the class hierarchy (the MRO), so a new subclass of `NotFoundError` gets a 404 automatically.
- **RFC 9457 problem details** give every error the same JSON shape with media type `application/problem+json`, including `request_id`.
- Unexpected exceptions return a generic 500. The full traceback is logged but never sent to the client, because leaking internals helps attackers.
- Validation errors report where the problem is and what is wrong, but never echo the submitted values back. Echoing input is an XSS and leakage risk.

### 2.6 Correlation IDs (`api/middleware.py`)
- Each request gets an ID, sent back in the `X-Request-ID` header.
- A valid incoming ID, for example from a load balancer, is reused so the request can be followed across systems.
- Incoming IDs must match `^[A-Za-z0-9._-]{8,64}$`. This blocks **log injection**, such as a newline in a header used to forge extra log lines.

### 2.7 Liveness vs. readiness (`api/routes/health.py`)
- **Liveness** asks "is the process alive?" If it fails, the platform restarts the container. It must not depend on the database, or a database outage would trigger pointless restart loops.
- **Readiness** asks "should traffic be sent here?" It runs pluggable checks and returns 503 if any fails. A check that crashes counts as failed instead of producing a 500.

### 2.8 Application factory (`api/app.py`)
`create_app(settings, readiness_checks)` builds a fresh app. Nothing happens at import time, and each test can build an app with its own settings. The factory also turns off `/docs` and `/openapi.json` in production.

### 2.9 Quality gates
| Tool | Catches |
|---|---|
| pytest + coverage | Behaviour regressions; untested code (fails below 85 %) |
| ruff | Bugs, insecure patterns (`S` rules), style, import order |
| mypy (strict) | Type errors before runtime |
| import-linter | Architecture violations, e.g. analytics importing the LLM layer |
| pre-commit | Runs the above before each commit and blocks `.env` files |
| CI (GitHub Actions) | Same checks on every push, plus a dependency audit and a secret scan |

`filterwarnings = ["error"]` turns warnings into test failures. That is how we found the Starlette `httpx` → `httpx2` deprecation immediately instead of months later.

## 3. Data flow of one request

```
client → uvicorn → CORS middleware → request_context_middleware (assign request_id, bind log context)
       → router (/health/live) → response
       ← middleware adds X-Request-ID, logs request_finished with duration
errors: InsightError → handler → problem+json;  unexpected → middleware → generic 500 + traceback logged
```

## 4. Common errors and fixes
| Symptom | Cause | Fix |
|---|---|---|
| `uv : The term 'uv' is not recognized` | uv's folder is not on PATH | `$env:Path = "$env:APPDATA\Python\Python313\Scripts;$env:Path"` |
| `Failed to hardlink files` warning | Cache and project on different drives (C: vs E:) | Harmless; silence with `$env:UV_LINK_MODE = "copy"` |
| `StarletteDeprecationWarning ... install httpx2` | Old test-client backend | Use `httpx2` (done) |
| `Startup aborted: Invalid configuration - IE_...` | Bad environment value | Fix the named variable in `.env` |
| import-linter: `include_external_packages=True` required | Forbidding a third-party package (fastapi) | Set it in `[tool.importlinter]` (done) |

## 5. Interview notes
- *"How do you make builds reproducible?"* A lock file with hashes, a pinned interpreter, and CI installing in locked mode (`UV_LOCKED=1`).
- *"How do you handle errors in an API?"* A domain exception hierarchy, one central mapping to RFC 9457 responses, a generic 500 for unexpected errors, and a correlation ID for support.
- *"Why liveness and readiness?"* To avoid restart storms and to route traffic only to healthy instances.

## 6. Verified results (2026-12-08, executed)
- `uv run pytest --cov`: **48 passed**, coverage **99.35 %**.
- `ruff check`, `ruff format --check`, `mypy` (strict, `src` + `tests`), `lint-imports` (3 contracts kept): all clean.
- `pip-audit` on the locked dependencies: no known vulnerabilities.
- Manual smoke test: invalid `IE_API_PORT` exits with code 1 and a clear message; the real server serves `/health/live` 200 and `/health/ready` 200, sends `X-Request-ID`, returns a problem-details 404 for unknown paths, and writes JSON logs.
- GitHub Actions CI on the first push (run 48014336020): **passed**. Both jobs succeeded: "Lint, type-check, test" and "Secret scan".

## 7. Knowledge check (answer before reading answers)
1. What is the difference between `pyproject.toml` and `uv.lock`, and which one guarantees CI runs the same versions as your laptop?
2. Why does `/health/live` not check the database?
3. Why does the API never return the exception message for unexpected errors? How does a user still get support?
4. What would import-linter report if someone added `from insight_engine.llm import client` inside `analytics/`, and why do we care?
5. Why does the middleware validate an incoming `X-Request-ID` instead of trusting it?

**Practical exercise:** add a `GET /health/version` endpoint that returns `{"version": ..., "environment": ...}`, reading the environment from `request.app.state.settings`. Write two tests: one checks the response, and one checks that the endpoint includes an `X-Request-ID` header. Run the full quality suite before you call it done.

**Expected learning outcome:** you can add an endpoint end to end, test it, and pass every quality gate, which is the workflow for every later phase.
