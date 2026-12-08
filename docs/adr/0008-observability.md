# ADR 0008: OpenTelemetry baseline plus Langfuse Cloud for LLM traces in development

- **Status:** Accepted (2026-12-08)
- **Decision register:** D-08

## Context
LLM behaviour must be traceable; self-hosting Langfuse v3 is too heavy for this machine.

## Decision
Always record usage/cost in our own tables and instrument with OpenTelemetry. Use Langfuse Cloud as the LLM trace UI in development with synthetic data only.

## Consequences
+ Vendor-neutral baseline; good trace UI.
- External account; never send real customer data to it without an explicit policy.
