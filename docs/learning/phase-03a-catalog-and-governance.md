# Phase 3a — Catalog and Governance: Learning Notes

## 1. What we built and why
Phase 4 will let an LLM choose which data to analyse. Before that happens, the platform must know **what data exists**, **who may see it**, **which columns are sensitive** and **where every version came from**. That is governance, and 3a builds it:

- **Catalog search** (FR-CAT-01): find datasets by name, description, tag or column name, even with a typo. Each result shows owner, freshness, quality score and certification.
- **Per-dataset permissions** (FR-CAT-06): reader, editor and owner grants, enforced in every dataset read, quality endpoint, upload, job lookup and search.
- **Curated metadata:** dataset description, tags, owner and classification; per column a description, a semantic-type override and a classification (public, internal, sensitive, PII).
- **PII detection** (FR-CAT-04): suggestions based on values and column names. A steward confirms or rejects each one; until then the column is **masked** for analysts and viewers.
- **Lineage** (FR-CAT-05): source → dataset version → quality report, as a typed graph that later phases extend.
- **Source health** (FR-CAT-07): last success, consecutive failures and the last error message for each data source.
- **Referential rule** (deferred from 2c): "every `orders.customer_id` exists in `customers.customer_id`".

Migration 0004 adds `dataset_permissions`, `column_annotations` and `lineage_edges`, plus health columns on `data_sources`. It also installs `pg_trgm` with a trigram index on dataset names. No new Python dependencies.

## 2. Concepts

### 2.1 RBAC and ACLs: two different questions
- **RBAC (role-based):** "What kind of *action* can this person take?" Only admins and stewards change data, rules or metadata.
- **ACL (per resource):** "Which *data* can this person touch?" Grants on a dataset.

A request must pass **both**. The ACL never widens the role: an analyst with an `owner` grant still cannot edit, because the role forbids editing. All rules live in one function, `catalog.access._decide`. The SQL filter used by list and search (`visible_datasets_clause`) implements the same rule; tests check both.

### 2.2 Opt-in restriction: backward compatibility
A dataset with **no grants** behaves exactly as in Phase 2: everyone in the organisation sees it. The first grant turns restriction on. Existing data and tests therefore kept working with no data migration. Two safety rules stop people locking themselves out:
- a non-admin who restricts a dataset becomes its owner automatically;
- the last owner cannot leave while other grants remain.

### 2.3 404, not 403, for hidden data
A user without a grant receives **404 Not Found**, the same answer as for a dataset that doesn't exist or belongs to another organisation (RLS). A 403 would confirm that the dataset exists, and its ID alone can leak information ("a dataset called *Layoffs 2027* exists"). We return 403 only when the user can *see* the dataset but may not change it. FR-CAT-06 said "403"; the approved Phase 3 exit criterion says 404, and this is the reason. Jobs are covered too: a job about a hidden dataset is also "not found".

### 2.4 Fuzzy and full-text search in PostgreSQL
- `ILIKE '%term%'`: substring match. The user's `%` and `_` are escaped, so they are matched literally.
- **Trigrams** (`pg_trgm`): a string is split into 3-letter pieces. `word_similarity('custmer', 'Customer Orders')` is high because most trigrams are shared, so typos still match. A GIN trigram index makes this fast on large catalogs.
- **Full-text search:** `to_tsvector('english', description) @@ websearch_to_tsquery('english', q)`. Words are reduced to stems, so "ships" matches "shipped".

Ranking adds these signals together: exact name match, then name match, then trigram similarity, then other hits. `matched_on` tells the user *why* each result matched.

### 2.5 Detecting PII: patterns plus checksums
A regular expression only checks the *shape* of a value, and many things have the shape of a card number. A **checksum** checks the *meaning*:
- **Luhn (mod 10)** for card numbers. Random 16-digit numbers pass only 10 % of the time, so a column must reach a ≥ 90 % pass rate on a sample.
- **ISO 13616 mod-97** for IBANs: move the first four characters to the end, turn letters into numbers (A = 10), and the remainder mod 97 must be 1.

Name hints (`email`, `dob`, `full_name`…) catch columns whose values look ordinary, such as a birth date. The synthetic customers file includes **decoys** on purpose: `reference_number` looks like a card number but fails Luhn, and `account_code` is a plain identifier. The test requires that **every** planted column is found and **no** decoy is.

### 2.6 Fail closed, then let a human decide
A suggestion is not a decision. A column is *treated* as PII (masked) until a steward reviews it (`classification_reviewed: false`). A steward's decision always wins, in both directions: "this is PII" and "this is not". It is stored by column **name**, so it carries over to the next version. Clearing it brings the suggestion back. Classification changes are audited with their before and after values.

### 2.7 Masking that leaks nothing
For users who may not see PII:
- top values, min/max and outlier samples are replaced by a fixed `•••`. There is no partial mask such as `j***@x.com`, which would reveal the length and the first letter.
- histograms are dropped, because their bucket bounds would reveal the min and max.
- quality-issue samples are masked too. For multi-column issues, the mask applies whenever *any* column is PII.

Masking lives in one module (`catalog.columns`), so every endpoint applies it the same way.

### 2.8 Lineage as a typed graph
Edges are `(from_type, from_id) --relation--> (to_type, to_id)`, with no foreign keys, so Phase 3b/3c can add metric versions and evidence without changing the table. The job that creates a node writes its edge **in the same transaction**, so a node can never exist without its lineage. A unique constraint with `ON CONFLICT DO NOTHING` makes job retries harmless.

### 2.9 Referential integrity across datasets
The rule runs an **anti-join**:
```sql
SELECT count(*) FROM orders_table s
WHERE s.customer_id IS NOT NULL
  AND NOT EXISTS (SELECT 1 FROM customers_view r WHERE r.customer_id = s.customer_id)
```
NULLs are skipped, because "missing" is the `not_null` rule's job. The rule checks against the other dataset's **current view**, and the message names the version used. At creation, the author must be able to read the referenced dataset, and the column types must be comparable. If the referenced dataset later disappears, the rule reports a `rule_error` instead of crashing the assessment.

## 3. Data flow
```
ingest job ──same transaction──► version ready + assess job + lineage(source→version) + source healthy
           └─ on failure ──────► version failed + source failing (count+1, public error message)
assess job ─► profiles + PII detection (read-only SQL, checksums in memory) + rules (incl. referential)
           ─► report + lineage(version→report)
API request ─► SecurityContext ─► RLS (organisation) ─► dataset ACL (404/403) ─► masking ─► response
```

## 4. Common errors and fixes
| Symptom | Cause | Fix |
|---|---|---|
| mypy: `rules.ReferenceTarget` not defined | A dataclass field named `rules` shadowed the module inside the class body | Import the class directly |
| `CHECK` constraint change not in the autogenerated migration | Alembic autogenerate does not compare CHECK constraints | Drop and recreate it by hand; use `op.f()` so the naming convention is not applied twice |
| Masking test expected `•••` as a text column's min | Text columns have no min/max at all | Check min/max on the date column instead |
| A steward could restrict a dataset by granting themselves "reader" | The auto-owner rule only covered grants to others | Refuse with 409 and explain how to do it safely |

## 5. Verified results (2026-12-08, executed locally)
- `uv run pytest --cov`: **324 passed**, coverage **96.20 %**. New in 3a: 9 database tests and 37 unit tests. The `catalog` package is at 94–100 %.
- **Permissions:** without a grant, every read path returns 404:
  - dataset, profile, report, rules, lineage, grants, job status (API);
  - re-assessment, and uploading a new version by name.

  The dataset is also absent from the list and from search. A 10-case role × grant matrix passes.
- **PII:** on the synthetic customers file, the six planted columns were suggested with the right kinds, and none of the four decoys was. Analysts see exactly those six columns masked; stewards see the values.
- **Referential rule:** the violation count equalled the number of orders that reference the three planted missing customers, computed independently from the generated rows.
- **Lineage and health:** edges recorded for every load and assessment. A failed load set `failing`, count 1 and the user-facing error message; the next success reset it.
- ruff, mypy (strict, 99 files), import-linter (3 contracts), `alembic check`, migration 0004 round trip: clean. Tests leave no `wh_t_*` schemas, reader roles or users behind.
- GitHub Actions: pull request #1 run 48073755111 and the `main` run 48074419046 after merge (commit 3884394) **passed**. There is no performance benchmark for PII detection on 1M rows: it adds one SQL pass over the text columns to the assessment, which was 34 s for 1M rows in 2c.

## 6. Knowledge check (answer before reading answers)
1. Explain the difference between RBAC and an ACL using this project. Why can't an analyst with an `owner` grant edit a dataset?
2. Why does a user without a grant get 404 rather than 403? Give a concrete leak that a 403 would cause.
3. A column of 16-digit order numbers matches the card-number regex in 100 % of rows. Why isn't it flagged as PII, and what would happen if we used the regex alone?
4. Why is an unreviewed PII suggestion masked, rather than shown until a steward confirms it? What is the cost of that choice?
5. Write the SQL for "orders whose `customer_id` doesn't exist in customers". Why are NULL customer IDs excluded, and which rule catches them instead?

**Practical exercise:**
1. Generate both files:
   - `uv run python -m insight_engine.synthetic.retail --rows 5000 --out orders.csv`
   - `uv run python -m insight_engine.synthetic.customers --orders 5000 --out customers.csv`

   Upload both with the API and worker running.
2. Call `GET /api/v1/datasets/<customers>/profile` as the admin. List the columns that have a `pii_suggestion` and the reason given for each. Explain why `reference_number` isn't among them.
3. Add a blocking referential rule on orders, `{"column": "customer_id", "ref_dataset_id": "<customers id>", "ref_column": "customer_id"}`, and re-run the report. Compare the violation count with the customer IDs the generator printed as "left out".
4. `PUT /api/v1/datasets/<customers>/permissions/<your user id>` with `{"level": "owner"}`. Then explain who in the organisation can still see the dataset and why.

**Expected learning outcome:** you can design and defend dataset-level access control, PII detection with checksums and fail-closed masking, catalog search with trigram and full-text matching, and a lineage graph, and you can explain each trade-off in an interview.
