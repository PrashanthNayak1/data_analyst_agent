# 11 — Risks and Mitigations

Likelihood (L) and Impact (I): High / Medium / Low. Reviewed at the end of every phase.

| ID | Risk | L | I | Mitigation | Owner / phase |
|---|---|---|---|---|---|
| R-01 | **LLM hallucinated numbers or conclusions** reach users | H | H | Evidence model, placeholder-only narratives, numeric claim verifier, templated fallback | Arch / 4–9 |
| R-02 | **Unsafe or wrong SQL** executed | M | H | Semantic-first compilation; AST validation; read-only per-org role; timeouts; malicious corpus in CI | 6 |
| R-03 | **Cross-tenant data leakage** | L | H | Schema-per-org warehouse, RLS on metadata, `SecurityContext` everywhere, isolation suite | 2, 11 |
| R-04 | **Prompt injection** via data/documents | M | H | Capability limits, structured outputs, no exfiltration tools, injection corpus | 4–8, 11 |
| R-05 | **Scope creep / overengineering** — trying to build all 8 agents and every feature at once | H | H | Strict phases with exit criteria; deterministic-first rule; MVP slice defined (roadmap §3) | All |
| R-06 | **Learning overload** — too many new technologies at once | H | M | Technologies introduced one phase at a time; learning notes + exercises per phase; React deferred to Phase 10 | All |
| R-07 | **Framework churn** (LangGraph/LangChain API changes) | M | M | Pin versions; wrap in own interfaces; minimal LangChain use | 5 |
| R-08 | **LLM cost overrun** during development/evals | M | M | Budgets per run/org; cheap models for dev; cache eval responses; nightly not per-commit real-LLM evals | 4, 12 |
| R-09 | **Machine resource limits (7.7 GB RAM)** slow development | H | M | Only Postgres in Docker during dev; cap WSL memory; hosted tracing; no local LLMs | 1–13 |
| R-10 | **Root-cause analysis produces plausible but wrong causes** | M | H | Planted-truth scenarios incl. "no change" case; statistical thresholds decided by code; confidence labels; correlation ≠ causation wording | 7 |
| R-11 | **Forecasts presented with false precision** | M | M | Intervals, back-test accuracy, baseline comparison, minimum-history rules | 7 |
| R-12 | **Data quality issues mislead analysis** | H | H | Quality checks on analysed slice; caveats; approval gate for blocking issues | 2, 4 |
| R-13 | **Python 3.13/3.14 package incompatibility** | M | M | Pin 3.13; verify wheels before adding deps | 1 |
| R-14 | **Windows-specific tooling issues** (paths with spaces, native libs like WeasyPrint) | M | L | Project on `E:\`; run native-heavy tools in containers; CI on Linux | 1, 9, 13 |
| R-15 | **Provider outage or rate limiting** | M | M | Retries with back-off; second provider via adapter; deterministic features keep working | 4 |
| R-16 | **Sensitive data sent to third parties** (LLM, tracing) | M | H | Data minimisation policy per org; PII masking; synthetic data in dev | 4, 11, 12 |
| R-17 | **Non-reproducible results** (changing data, models, prompts) | M | M | Dataset versions, metric versions, prompt registry, model pinning, code SHA in run records | 2–9 |
| R-18 | **Performance on large datasets** (pandas memory) | M | M | Push aggregation into SQL; sample for profiling with exact counts in SQL; DuckDB trial | 2, 7 |
| R-19 | **Evaluation sets too small or biased**, giving false confidence | M | M | Grow eval sets each phase; include adversarial/ambiguous cases; record variance across runs | 6, 12 |
| R-20 | **Security features built but untested** | M | H | Security properties claimed only with passing tests; scanners in CI | 11, 13 |

## Top three to watch

1. **R-05 Scope creep** — the requirement list is enterprise-sized. The roadmap defines a thin end-to-end MVP early so the system works before it grows.
2. **R-01 Hallucinated numbers** — the product's credibility depends on the evidence model; it is built in Phase 3–4, not bolted on in Phase 9.
3. **R-06 Learning overload** — the pace is set by understanding, not by lines of code.
