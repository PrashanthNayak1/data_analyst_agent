# Phase 2c — Profiling and Data Quality: Learning Notes

## 1. What we built and why

Every dataset version that loads successfully is now **assessed automatically**:

- column profiles: counts, missing values, distinct values, min/max, mean/median/standard deviation, quartiles, top values, histograms, outliers;
- missing values per column and per month;
- exact duplicate rows;
- the dataset's own validation rules.

The result is a quality report with a 0–100 score, issues graded *blocking*, *warning* or *info*, and sample rows that point back to the source-file line. A dataset can only be **certified** when its latest report has no blocking issue.

Why a company cares: an analysis is only as trustworthy as its input. "Revenue fell 12 %" means nothing if 8 % of March's rows are duplicates. Later phases (Phase 4: FR-DQ-07) will attach these findings as caveats to every analysis.

## 2. Concepts

### 2.1 Profiling in the database, not in Python
All statistics are SQL aggregates (`count`, `count(DISTINCT)`, `avg`, `stddev_samp`, `percentile_cont`, `width_bucket`, `date_trunc`). The worker receives a few numbers, never the million rows, so its memory stays constant whatever the table size. This is the "move compute to the data" principle.

### 2.2 Matching a reference implementation
"Standard deviation" has two definitions. **Population** (divide by n) is `stddev_pop`; **sample** (divide by n−1) is `stddev_samp`, which is the pandas default. Quantiles also have several definitions; `percentile_cont` interpolates linearly, like pandas. We chose the pandas conventions on purpose, so results can be checked against pandas.

### 2.3 Test oracle
The profile test does not hard-code expected numbers. pandas reads the **raw CSV**, handling missing values and the mixed `$`/date formats itself, computes the same statistics, and the test compares them. The two pipelines are independent: our readers + converters + SQL versus pandas parsing. That independence is what makes agreement meaningful. pandas is therefore a dev-only dependency.

### 2.4 Synthetic data with an answer key
`insight_engine.synthetic.retail` generates seeded retail orders and plants known problems: exact duplicates, repeated `order_id`s, missing values spelled `""`/`NA`/`null`, mixed date and currency formats, and quantity outliers. The `GroundTruth` is **measured from the generated rows**, not taken from the planting code, so a bug in the planting logic cannot make the answer key wrong. Tests then demand *exact* agreement: missing values per column and per month, duplicate counts, outlier rows.

### 2.5 Outliers: IQR vs robust z-score
- **IQR (Tukey):** outside [Q1 − 1.5·IQR, Q3 + 1.5·IQR]. Simple and distribution-free.
- **Robust z-score:** |0.6745·(x − median)/MAD| > 3.5. MAD is the median absolute deviation.
- The classic z-score uses the mean and standard deviation, which **the outliers themselves inflate**, so it can hide them. Medians are not pulled by a few extreme values.
- When MAD = 0 (more than half the values are identical), the robust score is undefined and we report `null`. We do not divide by zero.

### 2.6 Duplicates
- **Exact duplicates** use `GROUP BY` over all user columns. `GROUP BY` treats NULLs as equal, which is what people mean by "duplicate rows". *Extra rows* (what you would delete) are reported separately from *groups*.
- **Business-key duplicates** are a `unique` rule on chosen columns, such as `order_id`. Rows with NULL in the key are not compared, like a SQL UNIQUE constraint.

### 2.7 Validation rules
Rules are validated **when they are saved**, so mistakes are caught immediately:
- a discriminated union of typed configs (pydantic);
- unknown columns, wrong column types and invalid regexes are rejected.

At assessment time each row-level rule becomes a `WHERE` condition that selects violating rows. Columns are quoted identifiers and values are parameters. Each rule runs inside a **savepoint**, so one broken rule (for example, its column disappeared in a new version) produces a `rule_error` issue instead of aborting the whole assessment.

A bug the tests caught: a range rule with neither bound was accepted. Pydantic **field** validators don't run for fields left at their default, so the check had to be a **model** validator.

### 2.8 Score vs pass/fail
```
score = 100 × (0.35·completeness + 0.35·validity + 0.20·uniqueness + 0.10·conformance)
```
The components are kept in the report. A single number is fine for ranking, but people need to see *which* dimension is weak. `passed` is separate: **any blocking issue fails the report**. A 99.9 score with negative revenue in a finance table must not be certified.

### 2.9 Certification lifecycle
- certify → allowed only if the latest report of the current version passed;
- a new version becomes current → `certified` resets to false, because new data must be reviewed again;
- every rule change and certification is written to the audit log.

### 2.10 Read-only transactions
The assessor connects as `ie_ingest`, the owner of the warehouse tables, but sets `conn.read_only = True`. PostgreSQL then rejects any write in that transaction. This is defence in depth on top of code review.

## 3. Data flow
```
ingest job commits version "ready" ──(same transaction)──► enqueue assess_version
worker: load columns + enabled rules (ie_app, RLS)
      ─► read-only warehouse transaction (ie_ingest):
         profiles ─► missing by month ─► exact duplicates ─► rules (savepoint each)
      ─► pure scoring (assessment.py)
      ─► one unit of work: replace profiles, insert report + issues
API: GET profile / quality-report · POST quality-report (re-run) · rules CRUD · POST certify
```

## 4. Common errors and fixes
| Symptom | Cause | Fix |
|---|---|---|
| Range rule without bounds accepted | Field validators skip default values | `model_validator(mode="after")` |
| Booleans in top values as `True`/`False` | Python `str(bool)` | Render SQL spelling `true`/`false` |
| Issues listed info-before-warning | Alphabetical `ORDER BY severity` | `CASE` mapping blocking → warning → info |
| mypy: pandas stubs missing | pandas ships no type information | mypy override for `pandas.*` (test-only use) |
| One bad rule would abort the whole assessment | Error inside the transaction | Savepoint per rule (`conn.transaction()`) → `rule_error` issue |

## 5. Verified results (2026-12-08, executed locally)
- `uv run pytest --cov`: **275 passed**, coverage **95.83 %**. New in 2c: 6 database tests and 30 unit tests.
- Profiles equal pandas' independent computation (count, nulls, distinct, mean, median, sample std, min/max, quartiles).
- Planted problems were reported **exactly**:
  - missing values per column and per month;
  - exact duplicates;
  - repeated `order_id`s (unique rule);
  - outlier rows (both IQR and robust z).
- **Exit criterion:** 1,000,300 rows (80.7 MB, 12 columns) ingested in 47.7 s and profiled and assessed in 34.1 s. **Total 82.2 s**, against a target under 120 s. At this scale, 200 of 200 planted duplicates were found and missing values matched exactly.
- ruff, mypy (strict, 89 files), import-linter, `alembic check`, migration round trip: clean.
- GitHub Actions run 48032164456 on commit 16d4c45: **passed**. That run included migration 0003, the quality database tests and the pandas dev dependency.

## 6. Knowledge check (answer before reading answers)
1. Why are profile statistics computed with SQL aggregates instead of loading the table into pandas? When would you choose pandas anyway?
2. The test compares our profile with pandas. Why must pandas read the *raw CSV* rather than the warehouse table for the comparison to be meaningful?
3. Explain why the robust z-score uses the median and MAD. What happens when MAD is 0, and what do we report?
4. A dataset scores 99.4 but its report has `passed: false`. How is that possible, and why is it designed this way?
5. A steward adds a rule on column `discount`, and next month's file has no `discount` column. Walk through what the assessment does and why it doesn't fail entirely.

**Practical exercise:**
1. `uv run python -m insight_engine.synthetic.retail --rows 20000 --out orders.csv`, then upload it (README) with the API and worker running.
2. Open `GET /api/v1/datasets/<id>/quality-report`. Find the exact-duplicate issue and use a `source_lines` sample to locate those rows in `orders.csv`.
3. Add a blocking rule `{"name": "revenue positive", "rule_type": "range", "config": {"column": "revenue", "min": 0}, "severity": "blocking"}` and a `unique` rule on `order_id`. Re-run with `POST .../quality-report`, then explain the new score components and why certification succeeds or fails.

**Expected learning outcome:** you can explain how data quality is measured, scored and enforced, and defend the choice of SQL profiling, an independent oracle and blocking vs non-blocking issues in an interview.
