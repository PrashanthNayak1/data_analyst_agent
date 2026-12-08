# ADR 0002: Python 3.13 managed with uv

- **Status:** Accepted (2026-12-08)
- **Decision register:** D-02

## Context
Python 3.14 is the machine default, but scientific/data libraries lag new Python releases. Builds must be reproducible.

## Decision
`requires-python = ">=3.13,<3.14"`, `.python-version` pinned to 3.13. uv manages the virtual environment and `uv.lock`, which is committed. CI installs with `UV_LOCKED=1`.

## Consequences
+ Same dependency versions on every machine and in CI; fast installs.
- One more tool to learn; uv was installed from PyPI into the Python 3.13 user site (not on PATH by default).
