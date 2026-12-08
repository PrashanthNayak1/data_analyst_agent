# Phase 3b — Semantic Layer and Safe Execution: Learning Notes

## 1. What we built and why
In Phase 4 an LLM will answer questions like "revenue by region last quarter". If it wrote SQL itself, every answer would depend on it guessing joins, filters and definitions correctly, and every query would be a possible injection. Instead, the LLM will produce a typed **`QueryIntent`**. 3b builds everything that turns an intent into a trusted number:

- **Semantic model** (FR-CAT-02/03), defined by stewards:
  - **entities**: a dataset plus its primary key and time column;
  - **joins**: `orders.customer_id → customers`, always to the target's primary key;
  - **dimensions**: named columns people group and filter by;
  - **metrics**: named expressions with **immutable versions**.
- **Expression language**: a small SQL subset (`sum`, `count`, `count(distinct …)`, `avg`, `min`, `max`, arithmetic, `CASE`, `COALESCE`, `NULLIF`…), parsed with **sqlglot** and checked node by node against an allowlist.
- **Compiler**: intent → one deterministic, parameterised `SELECT`, plus a hash and the dataset and metric versions it reads.
- **Safe execution**: a new login role `ie_query` runs each query as the organisation's reader role, in a read-only transaction, with a timeout and a row cap.
- **PII masking** in results, and a refusal to filter on PII for non-stewards.
- **Query audit**: one append-only row per attempt (succeeded, rejected or failed).

Migration 0005 adds six tables (see `docs/architecture/06-database-design.md` §8). New dependency: sqlglot (MIT), pinned to 30.38.x.

## 2. Concepts

### 2.1 Why a semantic layer?
"Revenue" written by ten analysts gives ten numbers: one forgets refunds, one double-counts after a join. A semantic layer defines each metric **once**, reviewed by a steward, and every query reuses that definition. dbt's MetricFlow, Looker's LookML and Cube work the same way. For an AI system it also shrinks the problem: the LLM picks from a known list of names instead of writing code.

### 2.2 Parse, don't pattern-match
A regex cannot tell `sum(amount)` from `sum((SELECT password FROM users))`. We parse the expression into an **abstract syntax tree** (AST) and walk every node. Anything not on the allowlist (subqueries, unknown functions, comments, `;`, qualified columns like `other.table`) is rejected with a reason. An allowlist fails safe: a feature we never thought about is refused, not allowed.

### 2.3 Rewriting the tree for safety
After validation the compiler *changes* the tree:
- every division `a / b` becomes `CAST(a AS numeric) / NULLIF(b, 0)`. Division by zero yields NULL instead of an error, and integer division can no longer truncate silently (`7 / 2 = 3` in PostgreSQL);
- a metric's row filter becomes `sum(amount) FILTER (WHERE status = 'paid')`, so several filtered metrics can share one query and one scan.

### 2.4 Fan-out: the join that multiplies money
Join `orders` to `order_lines` and then `sum(orders.amount)`: every order is counted once per line, so revenue triples. This is the classic **fan-out** bug. We make it impossible rather than detect it:
- a join must point at the target's **primary key**;
- that key must be **proven unique and non-null** by the profile when the entity is declared;
- so each base row matches at most one target row (many-to-one), and totals can never grow.

Joins are `LEFT JOIN`, so orders whose customer is missing still count; their dimensions show as NULL.

### 2.5 One path only
If `orders → customers → regions` and `orders → stores → regions` both exist, "revenue by region" has two meanings. The model refuses a join that would create a second path, and the compiler finds paths with breadth-first search, so there is never a guess at query time.

### 2.6 Parameters, not strings
Filter values never appear in the SQL text. They travel as named, typed parameters (`%(p1)s::text`). The SQL is then identical for "North" and "South", so its **hash** identifies the *shape* of the query, and injection through values is impossible. Identifiers come only from the model and are quoted.

### 2.7 Defence in depth for execution
The compiler only produces `SELECT`s, but we assume it might one day be wrong. The database enforces the rules too:

| Layer | Stops |
|---|---|
| `ie_query` is `NOINHERIT`, so it has no rights until `SET LOCAL ROLE` | Reading anything without choosing an organisation |
| `ie_reader_<org>` has `USAGE`/`SELECT` on `wh_<org>` only | Reading another organisation's data, or `app` |
| `BEGIN READ ONLY` | Any write, even `CREATE TEMP TABLE` |
| `statement_timeout`, `search_path = pg_catalog`, `TimeZone = UTC` (transaction-local) | Runaway queries, function hijacking via search path, time zone drift |
| Fetch `max_rows + 1` rows | Memory blow-ups; tells us the result was truncated |

`ie_query` *can* switch to every organisation's reader role. Choosing the right one is the service's job, from the caller's security context. That is why the tests check both layers.

### 2.8 Determinism and fiscal time
The same intent on the same data must give the same SQL and the same rows. So:
- `today` is injected, not read from the clock inside the compiler;
- `ORDER BY` always ends with tie-breakers on every grouping column;
- column order is fixed (period, dimensions, metrics).

Fiscal quarters (D-27): with a year starting in April, shift the date back three months, truncate, then shift forward. `2026-05-10` → `2026-02-10` → `2026-01-01` → `2026-04-01` (fiscal Q1).

### 2.9 Immutable versions and audit
Changing "revenue" must not silently change last month's report. Each change creates a new `metric_versions` row, and only when the **canonical** definition changes: `SUM(amount)` and `sum(amount)` hash the same. Results carry the version ids. `metric_versions` and `query_audit` are append-only for the application role. Each audit row is written in **its own transaction**, so a failing query still leaves its record.

## 3. Data flow
```
QueryIntent (pydantic, bounded) ──► load_model (only datasets the user may read)
   ──► compile_intent: resolve names → join paths → render metrics (allowlisted AST,
       safe division, FILTER) → WHERE (time range, filters as parameters)
       → GROUP BY / ORDER BY / LIMIT max_rows+1 → sql_hash
   ──► execute_read_only as ie_query: SET LOCAL ROLE ie_reader_<org>, READ ONLY, timeout
   ──► mask PII for non-stewards ──► query_audit row ──► QueryResult
```
Any rejection (bad intent, unknown name, PII filter) or failure (timeout, database error) is audited and raised as a typed error.

## 4. Common errors and fixes
| Symptom | Cause | Fix |
|---|---|---|
| Safe-division rewrite did nothing on `a / b` | `node.replace()` on the root of a tree is a no-op | Use `tree.transform()` |
| Nested divisions only partly rewritten | One transform pass does not revisit the new nodes | Repeat until every `Div` has a cast numerator |
| mypy: `exp.Expression` is not a type | sqlglot 30 renamed the base class to `exp.Expr` | Annotate with `exp.Expr`; pin sqlglot to 30.38.x |
| `%` in a metric broke psycopg parameters | psycopg reads `%` as a placeholder | Escape as `%%` in compiled SQL |
| Row cap returned `max_rows + 1` rows, never "truncated" | The SQL's extra detection row was also passed to the executor as the cap | Separate "rows returned" from "rows fetched" |
| ie_query missing in local DB | Roles are created only by the init script on a fresh volume | Run `infra/postgres/changes/2026-12-08-query-role.sql` once |

## 5. Verified results (2026-12-08, executed locally)
- `uv run pytest --cov`: **447 passed**, total coverage **96.60 %**. The `semantic` and `sql_safety` packages are at **98 %** (execution 100 %, service 98 %, compiler 97 %).
- New tests:
  - 105 unit tests in `tests/unit/test_semantic_units.py`;
  - 12 database tests in `tests/db/test_semantic.py`.
- **Correctness:** 39 intents return exactly what hand-written SQL returns on the same data:
  - every aggregate, including `count(distinct …)`;
  - derived and filtered metrics;
  - joined dimensions (orphan orders and missing regions group as NULL);
  - all five time grains, absolute and relative ranges, and every filter operator;
  - ordering with limits.

  Fiscal quarters and years (fiscal year starting in April) match too.
- **Read-only:** `INSERT`, `DELETE`, `CREATE TABLE` and `CREATE TEMP TABLE` sent straight to `execute_read_only`, bypassing the compiler, all fail with "read-only transaction".
- **Isolation:**
  - org A's reader role gets "permission denied" on org B's table;
  - `ie_query` cannot switch to `ie_app`;
  - without `SET ROLE`, `ie_query` reads neither warehouses nor `app`. It is not a superuser and cannot inherit or create anything.
- **Model rules:**
  - a repeated key is refused as a primary key ("fan-out");
  - 24 invalid definitions are refused with the expected reason, including derived-metric cycles and mixed entities.
- **PII and permissions:**
  - analysts get e-mail values masked, and filtering on e-mail is refused;
  - a dataset restricted from the analyst disappears from their model.
- **Versions and audit:**
  - `sum(amount)` → `SUM(amount)` makes no new version, and a real change makes version 2;
  - results name the version they used;
  - the audit holds succeeded, rejected and failed rows, and `ie_app` cannot update them.
- **Limits:** a 0.2 s timeout stops `pg_sleep(2)`, and a 5-row cap returns 5 rows flagged as truncated.
- **Bug found by these tests:** with no `limit` in the intent, the compiler told the executor to return `max_rows + 1` rows, so results were one row over the cap and never flagged as truncated. Fixed: `CompiledQuery.limit` is now the number of rows returned, and the SQL fetches one extra row only when the cap applies. Covered by a unit test.
- Other checks: ruff, format, mypy (strict, 109 files), import-linter (3 contracts) and `alembic check` are clean, and `pip-audit` finds no known vulnerabilities. Tests leave no `wh_t_*` schemas or reader roles behind, and no leftover memberships of `ie_query`.
- GitHub Actions: pull request #2 run 48082048740 and the `main` run 48082092116 after merge (commit 240f518) **passed**, including the new database tests.

## 6. Knowledge check (answer before reading answers)
1. Why does the LLM produce a `QueryIntent` rather than SQL? Name two kinds of error this removes and one it does not.
2. Explain fan-out with a concrete example. Which two checks in this phase make it impossible, and why is a `LEFT JOIN` still safe?
3. Why parse expressions into an AST and allowlist nodes instead of blocklisting dangerous keywords?
4. The compiler only emits `SELECT`. Why do we still run inside `BEGIN READ ONLY` as a reader role? What does `NOINHERIT` add?
5. Two stewards save `SUM(amount)` and `sum( amount )` as new versions of "revenue". How many versions exist afterwards, and why does that matter for old reports?

**Practical exercise:**
1. In `tests/unit/test_semantic_units.py`, compile `{"metrics": ["revenue"], "dimensions": ["region"], "time_grain": "quarter"}` with fiscal start 1 and then 7. Print both SQL texts and explain every difference.
2. Try to define the metric `sum(amount) / count(order_id)` as *simple*. Then define it as *derived* from two simple metrics. Write down which rule decides, and the SQL produced.
3. As `ie_query` in `psql`, run `SELECT 1 FROM wh_<org>.<table>` without and then with `SET ROLE ie_reader_<org>`. Then `BEGIN READ ONLY; SET LOCAL ROLE …; CREATE TEMP TABLE t(i int);`. Explain each error.

**Expected learning outcome:** you can explain how a semantic layer guarantees consistent metrics, how AST allowlisting and parameterisation make generated SQL safe, why fan-out happens and how to rule it out structurally, and how database roles enforce read-only, per-tenant execution even if the compiler is wrong.
