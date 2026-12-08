# 08 — Deployment Architecture

Status: **Proposed**. Containerisation is implemented in Phase 13, but the code is written container-ready from Phase 1 (configuration via environment, stateless processes, logs to stdout).

## 1. Environments

| Environment | Purpose | Hosting | Data |
|---|---|---|---|
| `local` | Development on this Windows machine | Docker Compose (Postgres) + Python venv for API/worker | Synthetic |
| `ci` | Automated tests | GitHub Actions runners with PostgreSQL service container | Synthetic fixtures |
| `staging` | Demo / pre-release | Cloud (single small deployment) | Synthetic |
| `production` (reference design) | How a real company would run it | Cloud, managed services | Customer data |

## 2. Local development (fits 7.7 GB RAM)

```mermaid
flowchart LR
    subgraph Host [Windows 11 host]
        IDE[VS Code]
        VENV[Python 3.13 venv<br/>api + worker run natively<br/>hot reload]
        VITE[Vite dev server<br/>React, from Phase 10]
    end
    subgraph Docker [Docker Desktop / WSL2]
        PG[(postgres + pgvector)]
    end
    VENV --> PG
    VITE --> VENV
```

Rationale: running only PostgreSQL in Docker during development keeps memory low and debugging simple. A full `docker compose up` profile (api, worker, frontend, postgres) is added in Phase 13 for parity testing.

Practical memory budget (approximate): Docker Desktop/WSL2 ≈ 2 GB (cap it via `.wslconfig`), PostgreSQL ≈ 0.3–0.5 GB, API + worker ≈ 0.5–1 GB, VS Code + browser ≈ 2–3 GB.

## 3. Container images

| Image | Base | Notes |
|---|---|---|
| `insight-engine` (one image, two commands: `api`, `worker`) | `python:3.13-slim` multi-stage | Built from the lock file; non-root user; no compilers in final stage; healthcheck |
| `insight-frontend` | Node build stage → `nginx` (or static hosting) | Static SPA assets |
| `postgres` | Official `pgvector/pgvector` image matching chosen PG major | Dev/CI only; managed DB in cloud |

## 4. CI/CD (GitHub Actions)

```mermaid
flowchart LR
    PR[Pull request] --> L[Lint + type check]
    L --> T[Tests with Postgres service]
    T --> S[Security scans<br/>pip-audit, secret scan, SAST]
    S --> B[Build images]
    B --> CS[Container scan]
    CS --> M{Merge to main}
    M --> PUB[Push images to registry<br/>tag = git SHA]
    PUB --> MIG[Run migrations job<br/>staging]
    MIG --> DEP[Deploy staging]
    DEP --> SM[Smoke tests]
    SM --> REL{Manual approval}
    REL --> PROD[Deploy production<br/>reference]
```

- Dependencies and actions pinned (actions by commit SHA).
- Migrations run as a separate one-off job **before** the new version is deployed; migrations must be backward-compatible with the previous app version (expand → migrate → contract).
- Real-LLM evals run nightly using a separate, budget-capped API key.

## 5. Cloud reference architecture (provider decided in Phase 13, D-13)

```mermaid
flowchart TB
    U[Users] --> CDN[CDN / static hosting<br/>React SPA]
    U --> LB[HTTPS load balancer + WAF]
    LB --> API[API containers<br/>2+ replicas, autoscale]
    API --> DB[(Managed PostgreSQL<br/>with pgvector, PITR backups)]
    WK[Worker containers<br/>autoscale on queue depth] --> DB
    API --> OBJ[(Object storage<br/>uploads, reports)]
    WK --> OBJ
    API & WK --> SEC[Secret manager / KMS]
    API & WK --> OBS[Logs, metrics, traces]
    WK --> LLM[LLM provider APIs]
```

Candidate mappings:

| Need | AWS | Azure | GCP |
|---|---|---|---|
| Containers | ECS Fargate / App Runner | Azure Container Apps | Cloud Run |
| PostgreSQL + pgvector | RDS / Aurora PostgreSQL | Azure Database for PostgreSQL Flexible Server | Cloud SQL for PostgreSQL |
| Object storage | S3 | Blob Storage | Cloud Storage |
| Secrets/KMS | Secrets Manager + KMS | Key Vault | Secret Manager + KMS |

For a low-cost portfolio demo, a serverless container platform (Cloud Run or Azure Container Apps) with a small managed PostgreSQL instance is the cheapest credible option. Exact costs must be checked against current provider pricing at Phase 13; managed PostgreSQL is usually the largest fixed monthly cost.

## 6. Operational concerns

| Concern | Approach |
|---|---|
| Health | `/health/live` (process up), `/health/ready` (DB reachable, migrations current) |
| Scaling | API by CPU/requests; workers by queue depth |
| Zero-downtime deploys | Rolling updates; backward-compatible migrations |
| Backups / DR | Managed PITR; documented restore drill |
| Observability | JSON logs → platform log service; OpenTelemetry traces/metrics; LLM traces in chosen tool (D-08) |
| Configuration | 12-factor: everything via environment; validated at startup |
