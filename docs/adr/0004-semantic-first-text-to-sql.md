# ADR 0004: Semantic-first natural language to SQL

- **Status:** Accepted (2026-12-08)
- **Decision register:** D-04

## Context
Unrestricted LLM-generated SQL is unsafe and unreliable.

## Decision
The LLM outputs a typed `QueryIntent` (metrics, dimensions, filters, time range) compiled deterministically to SQL by the semantic layer. A validated (sqlglot AST) SQL fallback exists behind a feature flag. All execution is read-only, time-limited, row-limited and audited.

## Consequences
+ Consistent metric definitions, safer execution, testable compiler.
- Questions outside the semantic model need the fallback path or a model extension.
