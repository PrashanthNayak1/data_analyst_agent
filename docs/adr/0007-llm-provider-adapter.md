# ADR 0007: Own thin LLM provider adapter

- **Status:** Accepted (2026-12-08)
- **Decision register:** D-07

## Context
Need OpenAI and Gemini support, structured outputs, cost tracking and redaction without a heavy dependency.

## Decision
A small internal adapter over the official SDKs exposing typed structured-output calls with retries, usage and cost capture (Phase 4).

## Consequences
+ Small surface, full control, good learning value.
- We maintain model price tables and provider differences ourselves.
