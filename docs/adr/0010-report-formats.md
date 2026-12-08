# ADR 0010: Report formats: Markdown, HTML and PDF

- **Status:** Accepted (2026-12-08)
- **Decision register:** D-12

## Context
Executives need downloadable reports.

## Decision
Markdown and HTML in Phase 9; PDF via WeasyPrint running inside a container (native library requirements on Windows).

## Consequences
+ Simple, inspectable formats.
- No DOCX/PPTX unless requested later.
