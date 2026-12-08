# 00 — Workspace and Environment Inspection

| Field | Value |
|---|---|
| Phase | 0 — Requirements and architecture |
| Inspected on | 2026-12-08 |
| Workspace | `E:\data_analyst_agent` |
| Status | Complete |

## 1. Workspace contents

The workspace directory was **empty** at the start of Phase 0:

- No source code, configuration, documentation or data files.
- Not a Git repository (`.git` absent).
- No virtual environment, lock file or dependency manifest.

Consequence: there is no existing code to preserve and no prior architecture decision to respect. Every decision in this package is new and is marked **Proposed** until approved.

## 2. Development environment

Collected with read-only `--version` style commands. Nothing was installed or changed.

| Tool | Found | Version | Notes |
|---|---|---|---|
| Python (default `python`) | Yes | 3.14.2 | `C:\Python314` |
| Python launcher `py` | Yes | 3.14 (default), 3.13, 3.11, 3.10, 3.9 also installed | Several interpreters available side by side |
| pip | Yes | 26.3 | Bound to Python 3.14 |
| uv | **No** | — | Proposed as environment/lock tool (decision D-02) |
| Poetry | No | — | Not needed if uv is approved |
| Node.js | Yes | 24.13.0 | Sufficient for a React + TypeScript frontend |
| npm | Yes | 11.6.2 | |
| Git | Yes | 2.52.0 | Global user name is configured |
| Docker CLI | Yes | 29.10.1 | |
| Docker Compose | Yes | 5.8.1 | |
| Docker daemon | **Not running** | — | Docker Desktop must be started before Phase 2 database work |
| `psql` client | No | — | Optional; can use `docker exec` into the Postgres container instead |
| VS Code | Yes | 1.149.0 | |

### Hardware

| Resource | Value | Impact |
|---|---|---|
| CPU threads | 16 | Comfortable for tests and local services |
| RAM | **7.7 GB** | **Main constraint.** Docker Desktop + Postgres + API + worker + frontend dev server + IDE + browser will be tight. Self-hosting heavy observability stacks (Langfuse v3 needs Postgres, ClickHouse, Redis and object storage) or local LLMs is not realistic on this machine. |
| Disk `E:` | 98 GB total, 72 GB free | Sufficient |
| OS | Windows 11 Home | Docker Desktop runs Linux containers through WSL 2. Paths with spaces in the user profile (`C:\Users\prashanth Nayak`) can break some tools — keep the project on `E:\`. |

## 3. Findings that shape the architecture

1. **Greenfield.** We can choose a clean structure from day one (see the roadmap, Phase 1).
2. **Python version.** 3.14 is the default interpreter, but scientific and data libraries (statsmodels, scikit-learn, psycopg binary wheels, pgvector client) tend to lag new Python releases. **Proposal: pin Python 3.13** for the project and confirm wheel availability for 3.14 later (decision D-02).
3. **Limited RAM.** Prefer fewer services: one PostgreSQL instance (with pgvector) for metadata, warehouse and vectors; avoid Redis/ClickHouse/Kafka unless justified; use a hosted LLM API rather than local models; use a lightweight or hosted tracing option (decision D-08).
4. **Docker daemon off.** Not a blocker for Phase 1 (code structure, tooling, unit tests). Required from Phase 2.
5. **No Git repository.** Proposal: initialise Git at the start of Phase 1 with a `.gitignore` that excludes `.env`, data files and virtual environments.

## 4. What was deliberately not done

- No packages installed, no virtual environment created.
- No database created, Docker not started.
- No application code, no agents.
- Only documentation files under `docs/` and a root `README.md` were written.
