# Phase 2a — Database Foundation: Learning Notes

## 1. What we built and why

PostgreSQL now runs in Docker, with a migrated `app` schema, least-privilege roles and **row-level security**, so each organisation can only ever see its own metadata. `/api/v1/me` proves the chain end to end: identity → tenant context → RLS-filtered read.

Why a company cares: in multi-tenant SaaS, a cross-tenant data leak is the incident that ends customer trust. We enforce isolation **in the database**, so one forgotten `WHERE org_id = ...` in application code cannot leak data.

## 2. Concepts

### 2.1 Docker Compose and the init script
- `compose.yaml` declares the Postgres container: its image (`pgvector/pgvector:pg17`), a named volume (data survives restarts), a healthcheck, a memory limit, and a port bound to **127.0.0.1 only**.
- Scripts in `/docker-entrypoint-initdb.d` run **once**, when the data volume is first created. Ours creates the roles and databases. The same script runs in CI, so both environments match.
- Passwords reach SQL as psql variables (`:'app_pw'`), never by pasting strings into SQL. Pasting would be a quoting bug at best and an injection hole at worst.

### 2.2 Least-privilege roles
| Role | Purpose | Key restriction |
|---|---|---|
| `postgres` | Bootstrap superuser | Used only by the init script |
| `ie_migrator` | Owns schema, runs Alembic | Never used by the running app |
| `ie_app` | The running API | DML only; RLS applies; audit log is append-only |
| `ie_ingest` | Warehouse loading | Privileges come in 2b |

The test suite proves these limits by attempting forbidden operations as `ie_app`, such as `DROP TABLE`, `DISABLE ROW LEVEL SECURITY` and `UPDATE audit_events`. PostgreSQL rejects every one.

### 2.3 Migrations with Alembic
- A **migration** is a versioned, reviewable script that changes the schema. `alembic upgrade head` applies the pending ones and `alembic downgrade` reverses them.
- **Autogenerate** compares the models with the database and drafts the migration. You **must review** the draft. Here it put a circular foreign key in the wrong place, and it cannot see grants, policies or functions at all, so those were written by hand.
- `alembic check` fails if a model changed without a migration. It now runs in CI.
- **Never edit a migration after it has been shared.** We edited `0001` only because it had touched nothing but this machine's local databases.
- The **round-trip test** (upgrade → downgrade → upgrade) found a real bug. The `users` policy depends on `memberships`, so the downgrade must drop that policy first.

### 2.4 Row-level security (RLS)
```sql
CREATE POLICY tenant_isolation ON app.datasets TO ie_app
  USING      (org_id = NULLIF(current_setting('app.current_org_id', true), '')::uuid)
  WITH CHECK (org_id = NULLIF(current_setting('app.current_org_id', true), '')::uuid);
```
- `USING` filters what you can read, update or delete. `WITH CHECK` validates rows you insert or update.
- **Fail closed:** if no tenant is set, the expression is `NULL` and no row matches. A bug that forgets the context returns nothing instead of everything.
- RLS does **not** apply to superusers or, by default, to the table owner. Tests must therefore run as `ie_app`, or they prove nothing.

### 2.5 Unit of Work and transaction-local settings
- `UnitOfWork` gives one transaction: everything commits together or rolls back together.
- `set_config('app.current_org_id', ..., true)`: the `true` makes the setting **transaction-local**. Connection pools reuse connections, so a session-level setting could leak organisation A's context into organisation B's next request. A test proves it doesn't.

### 2.6 SECURITY DEFINER functions
- **The problem:** to find out which organisation a user belongs to, we must read `memberships`, but RLS hides every row until we know the organisation.
- **The solution:** `app.resolve_identity()` runs with its owner's rights and answers exactly one narrow question.
- **Hardening:**
  - Pin `search_path`, so a caller can't plant a fake function or operator that the privileged code would pick up.
  - Revoke execute from `PUBLIC` and grant it only to `ie_app`.
- **The subtle bug we hit:** with `search_path` pinned to `pg_catalog`, the `citext` case-insensitive `=` operator (which lives in `public`) was no longer found. PostgreSQL quietly used case-sensitive text equality instead. The fix was to name the operator explicitly: `OPERATOR(public.=)`. Lesson: security hardening can change behaviour, and only a test with `EMAIL.UPPER()` caught it.

### 2.7 UUIDv7 primary keys
Time-ordered (48-bit millisecond timestamp first), globally unique and not guessable. B-tree indexes stay compact because new keys arrive in order. Python 3.13 lacks `uuid.uuid7`, so `core/ids.py` implements RFC 9562, with a counter that keeps IDs ordered within the same millisecond.

### 2.8 Readiness with migration check
`/health/ready` now checks that the database is reachable **and** that `alembic_version` equals the code's head revision. An instance deployed with a forgotten migration reports 503 and receives no traffic.

### 2.9 Sync database access in FastAPI (D-19)
Endpoints and dependencies written as `def` (not `async def`) run in FastAPI's thread pool, so blocking database calls don't freeze the event loop. The async readiness check uses `anyio.to_thread.run_sync` for the same reason.

## 3. Request flow for `GET /api/v1/me`
```
request → middleware (request_id) → get_security_context (dev identity, local/test only)
        → app.resolve_identity(email, slug)  [SECURITY DEFINER, no tenant yet]
        → UnitOfWork(org_id) → set_config(app.current_org_id, true)
        → SELECT organizations  [RLS: only own org visible] → commit → response
```

## 4. Common errors and fixes
| Symptom | Cause | Fix |
|---|---|---|
| Connections take ~5 s | `localhost` tries IPv6 `::1` first; the container listens on IPv4 | Use `127.0.0.1` in URLs (done) |
| `cannot drop table ... other objects depend on it` | Policy depends on another table | Drop dependent policy first in downgrade |
| Case-insensitive lookup fails inside function | Pinned `search_path` hides the `citext` operator | `OPERATOR(public.=)` |
| `PostgreSQL test database is not reachable` | Container not running | `docker compose up -d postgres` |
| Init script didn't run | Volume already existed (runs only on first start) | `docker compose down -v` (**deletes local data**) then `up -d` |
| `got multiple values for keyword argument` | Test helper passed a setting twice | Merge dicts before calling |

## 5. Verified results (2026-12-08, executed)
- `uv run pytest --cov`: **92 passed**, coverage **95.27 %**. 35 of the tests run against real PostgreSQL as `ie_app`.
- `alembic check`: models and migrations in sync. Migration round trip passes.
- ruff, mypy (strict, 59 files), import-linter (3 contracts kept): clean.
- `pip-audit`: no known vulnerabilities. gitleaks: no findings in project files.
- Manual: `/health/ready` → `{"database": "ok"}`; `/api/v1/me` → dev user, dev org, `org_admin`.
- GitHub Actions with the Postgres service: the first run (48019040158) **failed**, because one test hard-coded the local password; fixed in 4e2965f. Run 48019588203 **passed**. After the fix: 93 tests, 96.19 % coverage.

## 6. Knowledge check (answer before reading answers)
1. Why must RLS tests connect as `ie_app` rather than `ie_migrator` or `postgres`?
2. What does the third argument `true` in `set_config('app.current_org_id', ..., true)` do, and what would go wrong with `false`?
3. Why does the policy use `NULLIF(current_setting(..., true), '')` instead of plain `current_setting(...)`?
4. What problem does `app.resolve_identity` solve, and why is its `search_path` pinned?
5. Name two things Alembic autogenerate cannot detect, and how we make sure they are still correct.

**Practical exercise:** using `docker exec -it insight-engine-postgres-1 psql -U ie_app -d insight_engine` (password `ie_app_dev_password`):
1. Run `SELECT count(*) FROM app.organizations;` and explain the result.
2. Run `BEGIN; SELECT set_config('app.current_org_id', '<dev org id from /api/v1/me>', true); SELECT slug FROM app.organizations; COMMIT;` and explain the difference.
3. Try `UPDATE app.audit_events SET action='x';` and explain the error.

**Expected learning outcome:** you can explain, and demonstrate live, how database-enforced tenant isolation works and why it is stronger than application filtering alone.
