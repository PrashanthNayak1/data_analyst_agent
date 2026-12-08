# Phase 2b — Ingestion Pipeline: Learning Notes

## 1. What we built and why

A user can upload a CSV, TSV or XLSX file. The API stores it and answers immediately with **202 Accepted** and a job id. A separate **worker** process then reads every row, detects a type for each column, and bulk-loads a typed PostgreSQL table into the organisation's own warehouse schema. Finally it records the version, its columns and an ingestion report in the catalog.

Why a company cares: data almost never arrives clean. Encodings differ, delimiters differ, spreadsheets start with title rows, ZIP codes have leading zeros, dates are ambiguous. A BI platform is only trustworthy if loading is **explainable** (every decision is in `ingestion_report`), **repeatable** (versioned and checksummed) and **safe**: a hostile file cannot stall the API, and one tenant cannot read another's data.

## 2. Concepts

### 2.1 Asynchronous request–reply (202 + polling)
Parsing 1M rows takes ~30 s, longer than an HTTP request should stay open. So `POST /datasets/uploads` does only cheap, bounded work: stream to disk while hashing, run magic-byte checks, insert a job row. It returns `202` with a `Location: /api/v1/jobs/<id>` header. The client polls that URL until the status is `succeeded` or `failed`.

### 2.2 A job queue inside PostgreSQL
```
queued --claim--> running --ok--> succeeded
                     |--transient error, attempts left--> queued (run_after = now + backoff)
                     |--input error / no attempts left--> failed
```
- **Transactional enqueue:** the job row is inserted in the same transaction as the dataset row. Either both exist or neither does. With an external broker you can commit data and then fail to publish the message.
- **`FOR UPDATE SKIP LOCKED`:** concurrent workers skip rows another worker is claiming instead of waiting. Each job goes to exactly one worker, and nobody blocks. A test proves it by locking one job from another connection.
- **Leases:** a claimed job records `locked_at`. If the worker dies, the lease expires and another worker reclaims the job. When no attempts are left, it is marked failed.
- **Why `app.claim_job` is SECURITY DEFINER:** row-level security hides other organisations' jobs from `ie_app`, but a worker serves *all* organisations. The function is the one narrow, audited door, with a pinned `search_path` and execute rights for `ie_app` only.

### 2.3 Idempotency keys
`ingest:{dataset}:{current version}:{sha256}:{sheet}`. Uploading the same file twice while the first job is queued returns the same job. If the job had failed, enqueueing resets it. Including the current version means "load this file on top of this state". If you re-upload an *older* file later, it is correctly a new request.

### 2.4 Retry policy: permanent vs transient errors
- `InsightError` (other than `ProviderError`) means the *input* is wrong (malformed rows, too many columns). The job fails at once with a user-facing message.
- Anything else (lost connection, bug) might be transient. It is retried with exponential backoff: 10 s, 20 s, 40 s… capped at 10 minutes.

### 2.5 Two-pass, full-scan type detection
- **Pass 1** streams every row, counts malformed rows (with line numbers) and feeds each value to a per-column `ColumnTypeDetector`. Memory is constant: one detector per column, not the data.
- **Pass 2** streams the file again, converts values to canonical text (`"$1,200.50"` → `1200.50`, `31/01/2026` → `2026-01-31`) and sends them with `COPY`.
- **Why not sample?** A sample of 1,000 rows can say "integer" when row 900,000 says `N/A`, and the load then fails late. Scanning everything costs one extra read, and the file is already on local disk.
- Rules worth remembering:
  - leading zeros mean an identifier (kept as text);
  - day/month order is decided by evidence; when nothing proves it, the column is flagged `ambiguous_date_order`;
  - values that are 95 % one type are reported as *near misses*, with samples.

### 2.6 Encoding detection (and a bug the tests found)
Order: BOM → strict UTF-8 → cp1252 if it reads about as well as charset-normalizer's best guess → that guess → latin-1. The first version trusted the library's top guess. A Windows-1252 file then became Baltic cp775, and "Café" read as "Caķ". For short Western text, single-byte code pages are statistically almost identical, so we now prefer cp1252 unless another encoding is clearly better (Cyrillic and Japanese still win).

### 2.7 `COPY` bulk loading
`COPY ... FROM STDIN` streams rows in one protocol operation instead of one `INSERT` round trip per row: typically 10–50× faster. Measured here: 1M rows in 29 s end to end, including both passes. If PostgreSQL rejects a value the detector accepted (a `DataError`), it becomes a `DataQualityError`, which is permanent and not retried.

### 2.8 Identifier safety
Column names come from files, which makes them untrusted input. Two layers:
1. `normalize_identifier`: `"Unit Price (€)"` → `unit_price`, de-duplicated, ≤ 55 bytes.
2. `psycopg.sql.Identifier`: always quoted.

Cleaning is for usability; **quoting is what makes it safe**. SQL types come from a fixed allow-list, never from input.

### 2.9 Warehouse isolation: schema + role per organisation
- `wh_<org>` is owned by `ie_ingest`. `ie_reader_<org>` (NOLOGIN) gets `USAGE` on the schema plus `ALTER DEFAULT PRIVILEGES ... GRANT SELECT ON TABLES`, so future tables and views are readable automatically.
- `ie_app` has no warehouse rights at all. Tests prove that the reader can SELECT but cannot INSERT or DELETE, and that one organisation's reader cannot use another organisation's schema.
- **CREATE ROLE has no IF NOT EXISTS.** Concurrent provisioning is serialised with `pg_advisory_xact_lock(hashtext('provision:<schema>'))`.

### 2.10 Versioned tables + a view
Each load creates an immutable table `ds_<id>_v<n>`. The friendly view `<dataset>` is dropped and recreated, in one transaction, to point at the newest version. Analyses can pin a version; users and the future NL→SQL layer see stable names.

### 2.11 Two connections, no distributed transaction
Metadata goes through `ie_app` (RLS) and warehouse DDL through `ie_ingest`. These cannot be one atomic transaction, so the **order** gives safety:
1. table + COPY → commit;
2. metadata (version `ready`, columns, current version) → commit;
3. view swap.

If something fails, the version is marked `failed` and its table is dropped. A retry reuses its version row, found by `ingestion_job_id`.

### 2.12 Upload safety
- Size limit enforced *while streaming*.
- Content-addressed storage `uploads/<org>/<sha256>.<ext>` with an atomic rename and a path-traversal guard.
- Extension allow-list; `.xlsm`, `.xls` and `.xlsb` rejected.
- Magic bytes checked; NUL bytes rejected in CSV.
- XLSX ZIP check: must contain `[Content_Types].xml`, no `vbaProject.bin`, ≤ 1 GB uncompressed, compression ratio ≤ 200 (zip-bomb defence).
- Parsing happens only in the worker.

Note: Starlette spools the whole multipart body before our code runs. A hard request-size cap belongs in the reverse proxy (Phase 13).

## 3. Data flow
```
POST /datasets/uploads ── role check (org_admin, data_steward) ── format + magic bytes
   └─ storage.save (hash, size limit) ── UoW: data source, dataset, duplicate check,
      enqueue(idempotency key), audit event ── 202 {job_id}
worker: claim_job ── verify checksum ── reserve version (row lock on dataset)
   ── pass 1 (types, malformed rows) ── ensure wh_<org> + reader role
   ── CREATE TABLE ── COPY (pass 2) ── text stats ── metadata + audit ── view swap ── succeeded
```

## 4. Common errors and fixes
| Symptom | Cause | Fix |
|---|---|---|
| `Café` loaded as `Caķ` | Encoding guesser picked cp775 for Western text | Prefer cp1252 unless another guess is clearly better |
| `(1,000.00) USD` detected as text | Currency regex expected `)` after the code | Allow `)` before or after; require balanced parentheses |
| A test ran against the dev DB | `get_settings()` reads `.env` from the working directory | Tests `chdir` to an empty temp dir |
| Customer codes classified `free_text` | Only unique codes counted as identifiers | Short, space-free, > 50 distinct → identifier (found by the 1M benchmark) |
| `permission denied` creating schema/role | Existing volume predates the new `ie_ingest` rights | Run `infra/postgres/changes/2026-12-08-ingest-role.sql` as `postgres` |
| Readiness test expected revision `0001` | The test pins the head revision on purpose | Updated to `0002` |

## 5. Verified results (2026-12-08, executed locally)
- `uv run pytest --cov`: **235 passed**, coverage **95.06 %**. New in 2b: 16 database tests (9 queue and worker, 7 ingestion end to end including warehouse privileges and the API) and 126 unit tests (type detection, readers, file safety, naming, scan logic, worker CLI).
- Type-detection labelled set: 32 columns, **100 %** correct (target ≥ 95 %).
- ruff, mypy (strict, 79 files), import-linter (3 contracts kept), `alembic check`: clean. pip-audit: no known vulnerabilities.
- Benchmark: a 1,000,000-row, 41.8 MB CSV loaded in **29.2 s (~34k rows/s)**, with upload/store/enqueue taking 0.17 s. Peak worker memory was **not measured**.
- Test cleanup verified: no leftover `wh_t_*` schemas or `ie_reader_t_*` roles.
- GitHub Actions run 48025818016 on commit 6cad7b7: **passed** (first run with the ingest-role database tests).

## 6. Knowledge check (answer before reading answers)
1. Why does the upload endpoint return 202 instead of 201? What must a client do next?
2. Two workers call `app.claim_job` at the same moment and only one job is queued. Walk through what `FOR UPDATE SKIP LOCKED` does for each. What would happen with plain `FOR UPDATE`?
3. A worker is killed (`kill -9`) halfway through a COPY. Trace what happens to the job, the dataset version and the half-written table, and to the next attempt.
4. Why is a `DataQualityError` not retried while a `ConnectionError` is? Give one example where retrying an input error would be harmful.
5. Column names are normalised *and* quoted. Why isn't normalisation alone enough to prevent SQL injection?

**Practical exercise:** with Postgres running, start `uv run insight-engine-api` and `uv run insight-engine-worker`.
1. Create a CSV with a ZIP-code column (`00501`), a `dd/mm/yyyy` date column and a `$` amount column. Upload it with `curl.exe` (README), poll the job, then open `GET /api/v1/datasets/<id>` and explain each column's `physical_type` and `semantic_type`.
2. Upload the same file again. Explain the response.
3. Add two rows with an extra field so that more than 5 % of rows are malformed. Upload it and explain the job's `error`.
4. In `psql` as `ie_app`, try `SELECT * FROM wh_dev_org.<view>;`. Explain the error and which role Phase 4 will use instead.

**Expected learning outcome:** you can explain how an upload becomes a typed, versioned, tenant-isolated table, and defend each reliability and security decision in an interview.
