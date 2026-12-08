# ADR 0001: Modular monolith with api and worker processes

- **Status:** Accepted (2026-12-08)
- **Decision register:** D-01

## Context
One developer, one domain, 7.7 GB RAM. Long agent runs must not block HTTP requests.

## Decision
One Python codebase with strict internal module boundaries, deployed as two process types: `api` (FastAPI) and `worker` (jobs and agent runs). Module boundaries are enforced by import-linter.

## Consequences
+ Simple deployment, debugging and transactions; modules can be extracted later.
- Discipline needed to keep boundaries; one bad dependency could couple modules (mitigated by import-linter in CI).
