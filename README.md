# Insight Engine — Enterprise AI Business Intelligence Platform

An agentic AI business-intelligence platform: connect business data, ask questions in natural language, investigate performance, detect anomalies, find root causes, forecast, and produce evidence-backed reports. The LLM plans and explains; deterministic SQL and Python compute every number.

**Status:** Phase 2a (database foundation) implemented, awaiting review. Phases 0-1 approved. See the [documentation index](docs/README.md).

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

# Start PostgreSQL (Docker Desktop must be running), create the schema, seed a dev user
docker compose up -d postgres
uv run alembic upgrade head
uv run insight-engine-db seed-dev

# Run the API on http://127.0.0.1:8000  (interactive docs at /docs)
uv run insight-engine-api
# then open http://127.0.0.1:8000/api/v1/me and http://127.0.0.1:8000/health/ready

# In a second terminal: the background worker that parses and loads uploads
uv run insight-engine-worker            # Ctrl+C to stop; --burst = exit when queue is empty

# Upload a file (202 + job id), then poll the job
curl.exe -F "file=@sales.csv" -F "dataset_name=Sales" http://127.0.0.1:8000/api/v1/datasets/uploads
curl.exe http://127.0.0.1:8000/api/v1/jobs/<job_id>

# After the job succeeds, a quality assessment job runs automatically
curl.exe http://127.0.0.1:8000/api/v1/datasets/<dataset_id>/profile
curl.exe http://127.0.0.1:8000/api/v1/datasets/<dataset_id>/quality-report

# Synthetic retail data with known (planted) quality problems
uv run python -m insight_engine.synthetic.retail --rows 10000 --out sample.csv
```

## Quality checks (the same ones CI runs)

```powershell
uv run pytest --cov          # all tests incl. database (needs postgres running)
uv run pytest -m "not db"    # tests that need no database
uv run alembic check         # models and migrations in sync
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
