# Phase 2 Proposal — Data Ingestion, Profiling, Validation and Database Layer

Status: **Approved** (2026-12-08). Progress: **2a implemented and pushed**; **2b implemented and approved** (2026-12-08); **2c implemented and approved** (2026-12-08). Phase 2 complete.

## 1. Current state (inspected 2026-12-08)

| Item | State |
|---|---|
| Code | Phase 1 foundation on `main`; CI green. All Phase 2 packages (`persistence`, `ingestion`, `quality`, `jobs`, `iam`, `domain`) are empty placeholders |
| Docker daemon | **Not running.** Docker Desktop must be started |
| WSL memory cap | No `%USERPROFILE%\.wslconfig` → WSL 2 may take up to ~50 % of RAM (≈3.9 GB) |
| Port 5432 | Free |
| `psql` | Not installed (not needed: `docker exec` into the container) |

## 2. What Phase 2 builds and why

This phase lets an organisation upload a CSV or Excel file and get back a **versioned, typed, profiled dataset with a data quality report**, all stored in PostgreSQL with tenant isolation in place from the start.

Why a company needs it: every later answer depends on this data. If ingestion silently drops rows, guesses types wrongly or mixes organisations' data, every forecast and report built on it is wrong. "Garbage in, garbage out" is the main way BI projects fail.

## 3. Sub-milestones (each ends with tests, notes and a knowledge check)

### 2a — Database foundation
- `compose.yaml` with a single PostgreSQL service (pgvector image, PostgreSQL 17 if the image and managed clouds support it at implementation time), with a named volume, healthcheck and memory limit.
- SQLAlchemy 2 engine/session setup, unit-of-work, repository pattern.
- Alembic migrations for the `app` schema: `organizations`, `users`, `memberships`, `data_sources`, `datasets`, `dataset_versions`, `dataset_columns`, `jobs`, `audit_events` (minimal).
- Database roles (`ie_migrator`, `ie_app`, `ie_ingest`, per-org `ie_reader_<org>`) and **row-level security** on tenant-owned tables.
- Development identity: a seeded *dev organisation* and *dev user*. A `SecurityContext` is built from configuration **only when `IE_ENVIRONMENT=local|test`**; the app refuses this mode in staging/production. Real login comes in Phase 11.
- Readiness check: database reachable and migrations at head.
- Test infrastructure: a separate test database, with each test inside a rolled-back transaction.

### 2b — Ingestion pipeline
- File storage interface with a local-disk implementation (`data/` is git-ignored); S3 comes later.
- Upload API: `POST /api/v1/datasets/uploads` (multipart). Validates size, extension and magic bytes, stores the file with a SHA-256 checksum, and enqueues a job → `202 Accepted {job_id}`.
- PostgreSQL job queue (`FOR UPDATE SKIP LOCKED`), idempotency keys, retries, and a worker command `uv run insight-engine-worker`.
- CSV: encoding detection (UTF-8, UTF-8-BOM, Latin-1), delimiter sniffing, malformed rows reported with line numbers.
- Excel `.xlsx`: sheet selection and header-row detection; `.xlsm`/`.xls` rejected.
- Type detection: integer, decimal, currency, date/datetime, boolean, category, ID and free text, from a sample with confidence scores.
- Warehouse: per-org schema `wh_<org>`, table per version, bulk load with `COPY`, view pointing to the current version.
- Versioning: an immutable `dataset_versions` row with checksum, row count and schema snapshot. Identical re-uploads are detected.
- `GET /api/v1/jobs/{id}` for status.

### 2c — Profiling and data quality
- Column profiles (counts, nulls, distinct, min/max, mean/median/stddev, top values, histogram), computed **in SQL** where possible so large tables don't need to fit in memory.
- Missing-value analysis per column and per time period.
- Exact and business-key duplicate detection.
- Validation rules (not-null, range, allowed values, regex, uniqueness, freshness), configurable per dataset.
- Quality report with score and blocking/non-blocking issues.
- Outlier flags (IQR / robust z-score).
- **Seeded synthetic data generator** (retail company, with planted duplicates, missing values and mixed formats), needed for tests now and for analytics/RCA evaluation later.
- Endpoints for profiles and quality reports.

Out of Phase 2 (per approved roadmap): PostgreSQL and REST source connectors (Phase 3), catalog search, semantic layer and lineage (Phase 3).

## 4. Exit criteria (from the approved roadmap, measured by executed tests)

| Criterion | Target |
|---|---|
| 1 M-row CSV ingested + profiled | < 2 minutes on this machine |
| Type detection accuracy on labelled fixtures | ≥ 95 % |
| Injected duplicates and missingness | Reported exactly |
| Malformed rows | Reported with line numbers, never silently dropped |
| Migrations | upgrade → downgrade → upgrade passes (locally and in CI) |
| Reader role | Cannot INSERT/UPDATE/DELETE/DDL (test proves the database rejects it) |
| Tenant isolation | Org A cannot read org B's datasets via API or reader role |
| Identical re-upload | Detected by checksum; no duplicate version |
| Coverage | ≥ 85 % on `quality` and `ingestion` |
| CI | PostgreSQL service container; all suites green |

## 5. Decisions requiring approval

| ID | Decision | Recommendation | Alternatives |
|---|---|---|---|
| D-18 | Runtime dependencies | `sqlalchemy` 2.x, `psycopg[binary]` 3.x (LGPL, used unmodified), `alembic`, `pandas`, `numpy`, `openpyxl`, `charset-normalizer`, `python-multipart` (required by FastAPI for uploads). Versions pinned after checking Python 3.13 wheels and advisories | `asyncpg` driver; Polars instead of pandas |
| D-19 | Sync vs async database access | **Synchronous SQLAlchemy** in Phase 2 (FastAPI runs `def` endpoints in a thread pool; the worker is naturally sync). Simpler to learn and debug; revisit if load tests show a need | Async SQLAlchemy + asyncpg throughout |
| D-20 | Database in tests | **Real PostgreSQL**: the Compose container locally (separate `insight_engine_test` database) and a `services: postgres` container in CI. No testcontainers dependency (saves RAM, avoids Docker-in-test complexity on Windows) | testcontainers-python; SQLite (rejected: no RLS, roles or dialect parity) |
| D-21 | Development identity | Seeded dev org/user via config, allowed only in `local`/`test` environments and enforced at startup | Build minimal real login now |
| D-22 | Upload limits | Default max 100 MB per file, 2 M rows, 500 columns, all configurable via `IE_*` settings | Other limits |

## 6. Things you will need to do

1. **Start Docker Desktop** (and enable "Start Docker Desktop when you sign in" if you like).
2. **Recommended:** cap WSL 2 memory so Docker cannot starve the machine. Create `%USERPROFILE%\.wslconfig`:
   ```ini
   [wsl2]
   memory=3GB
   swap=2GB
   ```
   then run `wsl --shutdown` and restart Docker Desktop. This is a system setting, so it is yours to apply.

## 7. Risks for this phase

| Risk | Mitigation |
|---|---|
| RAM pressure during 1 M-row tests | Stream files in chunks; profile in SQL; WSL cap |
| RLS misconfiguration gives a false sense of isolation | Tests run as the real app role (not a superuser, which bypasses RLS) |
| Type detection mistakes (e.g. ZIP codes as integers, `01/02/2026` day-month ambiguity) | Confidence scores, ambiguity flags, user overrides stored per column |
| Windows/Linux differences (paths, line endings, encodings) | CI on Linux; fixture files committed with `.gitattributes` binary rules |
| Phase size | Three sub-milestones with separate reviews |
