# Insight Engine — Enterprise AI Business Intelligence Platform

An agentic AI business-intelligence platform: connect business data, ask questions in natural language, investigate performance, detect anomalies, find root causes, forecast, and produce evidence-backed reports. The LLM plans and explains; deterministic SQL and Python compute every number.

**Status:** Phase 1 (engineering foundation) implemented, awaiting review. See the [documentation index](docs/README.md).

## Developer quick start (Windows PowerShell)

Prerequisites: Python 3.13 (`py -3.13 --version`) and uv.

```powershell
# One-time: make uv available (it was installed into the Python 3.13 user scripts folder)
$env:Path = "$env:APPDATA\Python\Python313\Scripts;$env:Path"
uv --version

# Create .venv and install the exact locked dependencies
uv sync

# Local configuration (never commit .env)
Copy-Item .env.example .env

# Run the API on http://127.0.0.1:8000  (interactive docs at /docs)
uv run insight-engine-api
```

## Quality checks (the same ones CI runs)

```powershell
uv run pytest --cov          # tests + coverage (threshold 85%)
uv run ruff check .          # lint
uv run ruff format --check . # formatting
uv run mypy                  # strict type checking
uv run lint-imports          # architecture boundaries
uv run pre-commit install    # run checks automatically on every commit
```

## Layout

```
src/insight_engine/   application package (core + api implemented; other modules are placeholders)
tests/                unit and API tests
docs/                 requirements, architecture, ADRs, learning notes
.github/workflows/    CI pipeline
```
