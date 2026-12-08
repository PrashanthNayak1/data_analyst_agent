# ADR 0003: LangGraph for agent orchestration, deterministic first

- **Status:** Accepted (2026-12-08)
- **Decision register:** D-03

## Context
Agents need explicit state, conditional routing, checkpoints, human approval and budgets.

## Decision
Use LangGraph for orchestration (from the new Phase 6). Capabilities start as deterministic workflow nodes; LLM decisions only where language judgement is needed. LangChain only where it removes real work.

## Consequences
+ Governance features built in; testable graphs.
- Fast-moving framework: pin versions and wrap behind our own `agents` module.
