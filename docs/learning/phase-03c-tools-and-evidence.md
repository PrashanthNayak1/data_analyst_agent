# Phase 3c — Analytical Tools and Evidence: Learning Notes

## 1. What we built and why
3b made every query safe and correct. 3c makes every result **provable** and gives Phase 4's agent its toolbox:

- **Evidence records** (D-25): every returned result writes exactly one append-only record. It holds:
  - inputs: intent, parameters, and the exact dataset and metric versions;
  - method: SQL hash, plus function and code version for tools;
  - outputs, and a **result hash** over them.
- **Five tools**, pure Python on query results (no LLM, no pandas at runtime):
  - `describe`: count, missing, sum, mean, standard deviation, quartiles (FR-ANL-01);
  - `kpi`: a metric for one period, with period-over-period and year-over-year change (FR-ANL-02);
  - `compare`: share of total, and difference from a baseline segment or the average;
  - `rank`: top or bottom N, ties sharing a rank (FR-ANL-04);
  - `pareto`: the few segments that make up 80 % of the total (FR-ANL-04).
- **API:**
  - semantic model: read, define, version, settings;
  - `POST /api/v1/queries` and `POST /api/v1/tools/{name}`, both returning an `evidence_id`;
  - evidence lookup, with the SQL behind it, and evidence lineage.

Migration 0006 adds `evidence_records` and two lineage node types. New dev-only dependency: hypothesis (property tests).

## 2. Concepts

### 2.1 Evidence: a receipt for every number
In Phase 4 an LLM will write the narrative. The rule (architecture §6.3) is that the LLM never writes a number: it cites evidence, and a validator checks every number against it. That only works if **every** number has a record. So there is exactly one door, `AnalysisService`, and it writes the record before returning. The test calls every registered tool and checks the count of records goes up by exactly one each time, and by zero for failures.

A tool runs one query. The query is audited in `query_audit`, but the *tool's* record is the evidence: it stores the query's SQL hash and audit id. One result, one record, with no double counting.

### 2.2 Hashes make results checkable
`result_hash = sha256(canonical JSON of the outputs)`. Canonical means sorted keys, fixed separators, and dates as ISO strings, so the same values always produce the same text. Then:
- re-running the same inputs on the same versions gives the **same hash** (tested);
- a new metric version gives a **different hash and different version ids**, and the record says which version changed (tested).

### 2.3 Percent change is not always a number
| From → to | Naive % | What we return |
|---|---|---|
| 100 → 120 | +20 % | +20 % (`ok`) |
| −100 → −50 | −50 % (wrong sign!) | **+50 %**: we divide by \|base\|, so a halved loss reads as an improvement |
| 0 → 40 | division by zero | no %, absolute +40, status `zero_base` |
| −20 → 30 | −250 % (meaningless) | no %, absolute +50, status `sign_change` |
| no data → 40 | −100 % if missing = 0 | status `missing_previous` |

A month with no rows is **missing, not zero**. Treating it as zero invents a −100 % change.

### 2.4 Periods must match the database exactly
The KPI tool computes "the previous month" and "the same month last year" in Python, then looks them up in rows that PostgreSQL bucketed with `date_trunc`. If the two disagree on where a period starts, values silently go missing. So the Python rules copy PostgreSQL's:
- weeks start on Monday;
- fiscal quarters and years shift by the fiscal start month.

Property tests check that every day lies inside its period, that period starts are fixed points, and that a year ago is 359–366 days back.

### 2.5 Property-based testing
Hand-picked examples test what you thought of. **hypothesis** generates hundreds of inputs and checks *properties* that must always hold:
- the sign of the percentage matches the direction of the move;
- `min ≤ p25 ≤ median ≤ p75 ≤ max`;
- Pareto cumulative shares never decrease and end at 100 %;
- the vital few reach the threshold, and one fewer would not.

When a property fails, hypothesis **shrinks** the input to the smallest failing example. The profile is derandomised, so CI and your laptop run the same examples.

### 2.6 Ties, missing values and determinism in rankings
- **Competition ranking** ("1, 1, 3"): equal values share a rank and the next rank is skipped. That is how sports tables and most BI tools rank.
- Equal values are ordered by label, so the same data always gives the same list.
- Groups with no value are counted (`excluded_missing`) and left out, never ranked as zero.

### 2.7 Refuse instead of being quietly wrong
- If a query hits the row cap, `compare`, `rank` and `pareto` **refuse**: a share of the first 10,000 groups isn't a share of the total.
- Pareto refuses negative values: with refunds netting against sales, "share of total" stops meaning anything.
- A refusal returns a clear message and writes no evidence.

### 2.8 Who may read evidence
A record may contain values only its author could see: stewards see unmasked PII. Until Phase 6 adds shared runs and reports, a record is readable by its **author and org admins**, and only while they can still read every dataset it used. Everyone else gets 404, so hidden records are indistinguishable from missing ones (3a's rule).

## 3. Data flow
```
POST /tools/kpi {metric, time_grain, period?}
  → validate params (pydantic) → clock: today + fiscal start
  → build QueryIntent (period, previous, year-ago window) → QueryService.run (3b: audited)
  → refuse if truncated → kpi() pure function → outputs (JSON)
  → evidence.record: inputs + method + outputs + result_hash + lineage edges (one transaction)
  → {tool, evidence_id, query_id, output}
```

## 4. Common errors and fixes
| Symptom | Cause | Fix |
|---|---|---|
| hypothesis `DeadlineExceeded` on the first run | Default 200 ms deadline per example; a cold start is slower | Shared profile with `deadline=None` and `derandomize=True` |
| ruff F811 when test modules import shared fixtures | Each fixture parameter "redefines" the imported name | Register shared fixtures once, in `tests/db/conftest.py` |
| mypy rejected the tool table | Intent builders had different signatures | One signature for all: `(params, clock)` |
| Test expected `REVENUE / x` to equal `revenue / x` | Metric names are case-sensitive identifiers; only SQL keywords and functions are case-insensitive | The product was right; the test now changes only whitespace |

## 5. Verified results (2026-12-08, executed locally)
- `uv run pytest --cov`: **488 passed**, total coverage **96.94 %**. `analytics`, `semantic` and `catalog` together are at **98 %**. Per module: tools, KPI and descriptive 100 %; evidence and segments 99 %.
- New tests:
  - 35 unit tests in `tests/unit/test_analytics_units.py`, 7 of them hypothesis properties;
  - 5 database tests in `tests/db/test_analysis.py`.
- **Evidence:**
  - each of the 5 tools and the plain query writes exactly one record, whose id is returned;
  - 6 failure paths write none: unknown tool, bad parameters, unknown metric (as a tool and as a query), missing baseline, truncated result;
  - records are append-only for `ie_app`.
- **Correctness against hand-written SQL:**
  - KPI March 2026 vs February 2026 and March 2025;
  - the default period (last complete month);
  - a period with no data (`missing_current`);
  - fiscal Q1 (April–June) vs the previous quarter;
  - compare (vs "paid"), rank (top 2 regions), Pareto (50 %) and describe.
- **Reproducibility:** the same call gives the same result hash. A new metric version changes the hash and the version ids.
- **Visibility:**
  - author and admin can read a record; another analyst gets 404;
  - restricting one dataset hides every record that used it;
  - lineage shows both dataset versions, their sources and the metric version, and the dataset's own lineage now ends in the evidence.
- **API:**
  - model read, metric create and version, version history;
  - 403 for analysts defining the model; 422 for bad settings, bad tool parameters and unknown metrics;
  - org B sees none of org A's evidence, lineage, metrics or versions;
  - a clear `configuration_error` when `IE_QUERY_DATABASE_URL` is not set.
- Checks:
  - ruff, format, mypy (strict, 120 files), import-linter (3 contracts), `alembic check`: clean;
  - migration 0006 round trip on the dev database: clean;
  - `pip-audit`: no known vulnerabilities;
  - tests leave no schemas, roles, organisations or evidence behind.
- Not yet run in GitHub Actions; that happens when the branch is pushed.

## 6. Knowledge check (answer before reading answers)
1. Why must there be exactly one evidence record per result, and why does the tool's query not get its own record?
2. A region's loss goes from −200 to −50. What percentage change does `change()` report, and why is dividing by the raw base wrong?
3. Revenue has no rows for February. Why is reporting March's change as "missing previous" better than −100 % or +∞ %?
4. Why does the `rank` tool refuse a truncated result while the `query` endpoint just flags it?
5. What does a property test give you that ten hand-written examples don't? Name one property of Pareto analysis and explain why it must hold.

**Practical exercise:**
1. With the API running (`IE_QUERY_DATABASE_URL` set), call `POST /api/v1/tools/kpi` with `{"metric": "revenue", "time_grain": "quarter"}`. Then fetch the evidence and its lineage. Find the SQL, the parameters and the dataset version that produced the number.
2. Call the same tool twice and compare `result_hash`. Then publish a new `revenue` version with a filter, call it again, and explain every field of the record that changed.
3. Write a hypothesis property for `compare()`: segment shares sum to 1 when the total is positive. Run it and see whether hypothesis finds a counter-example. Hint: think about a total of zero, and about floating-point rounding.

**Expected learning outcome:** you can explain how evidence records and result hashes make analytical results auditable and reproducible, handle the edge cases of percentage change and period comparison correctly, and use property-based testing to find edge cases that hand-picked examples miss.
