# ADR 0013: PostgreSQL as the analytical engine

- **Status:** Accepted (2026-12-08)
- **Decision register:** D-17

## Context
Target data volume is up to ~10 M rows per table.

## Decision
Run warehouse queries in PostgreSQL. Trial DuckDB only if profiling misses NFR-PERF-04.

## Consequences
+ One engine to secure and operate.
- Slower than columnar engines on very large scans.
