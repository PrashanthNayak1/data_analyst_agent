# ADR 0006: PostgreSQL-backed job queue

- **Status:** Accepted (2026-12-08)
- **Decision register:** D-06

## Context
Ingestion and agent runs need background execution; RAM is limited.

## Decision
Jobs are rows in `app.jobs`, claimed with `SELECT ... FOR UPDATE SKIP LOCKED`, with idempotency keys and retry counts. No Redis initially.

## Consequences
+ One fewer service; jobs enqueued in the same transaction as the triggering write.
- Polling latency (~1 s); revisit if throughput demands a broker.
