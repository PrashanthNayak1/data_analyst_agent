# ADR 0009: No Streamlit; Swagger UI and CLI scripts until React

- **Status:** Accepted (2026-12-08)
- **Decision register:** D-10

## Context
Early validation is useful, but throwaway UI code costs time.

## Decision
Use FastAPI's interactive docs (`/docs`) and CLI demo scripts for validation until the React frontend in Phase 10.

## Consequences
+ No throwaway code; API-first design.
- Fewer visual demos before Phase 10.
