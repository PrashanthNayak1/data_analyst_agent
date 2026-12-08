# Phase 4 — LLM layer and retrieval agent

Status: built 2026-12-08 (Lean mode: one review for the whole phase).

## What it does

`POST /api/v1/ask` with `{"question": "Top 5 regions by revenue last quarter?"}`:

1. The **retrieval agent** shows the model the names and labels of the metrics and dimensions the user may see. It never shows data values, table names or SQL.
2. The model answers with a strict JSON **intent draft**: one of query, clarify or cannot_answer.
3. The draft is validated into a `QueryIntent`. It then runs through the **tool registry** (the retrieval agent may call only `run_query`), the semantic compiler and read-only execution, and an **evidence record** is written.
4. The **quality node** adds the caveats of the data used (blocking or warning issues, never assessed, certified or not).
5. The response has the rows, the intent, the evidence id, the caveats, and the LLM spend (model, calls, tokens, cost in USD).

## Pieces

| Module | Role |
|---|---|
| `llm/types.py` | Provider-neutral `LLMProvider` protocol, `Completion`, transient vs permanent errors |
| `llm/openai_provider.py` | OpenAI SDK adapter: strict structured outputs; the SDK's own retries are off |
| `llm/client.py` | `LLMClient.structured()`: retries with back-off, one repair of an unusable answer, one `llm_usage` row per call |
| `llm/prompts.py` | Versioned prompts; each prompt's hash is pinned by a test |
| `llm/pricing.py` | USD per 1M tokens (list prices, dated) → `cost_usd` per call |
| `llm/schema.py` | Pydantic schema → OpenAI strict-mode schema |
| `agents/registry.py` | Tools, per-agent allowlists, audited denials |
| `agents/retrieval.py` | Question → intent → answer, with one repair when validation or the compiler rejects the intent |
| `agents/quality.py` | Deterministic caveats (no LLM) |

## Safety properties

- The model can only produce a typed intent. SQL comes from the compiler, permissions from the security context, and execution runs as a read-only role. A prompt injection has nothing dangerous to call.
- Hidden datasets are never described to the model, and the compiler refuses them anyway.
- Prompt and answer texts are never stored or logged. Only counts, cost, model, prompt version and status are kept.

## Configuration

- `IE_OPENAI_API_KEY` (or `OPENAI_API_KEY`) goes in `.env`, never in git.
- `IE_LLM_MODEL` defaults to `gpt-5-mini`; `IE_LLM_REASONING_EFFORT` defaults to `low`.
- `IE_QUERY_DATABASE_URL` is required too. Without both, `/ask` returns `configuration_error`.

## Tests

- **Unit tests:** pricing, the strict schema, the prompt hash, draft → intent, and how the OpenAI errors are mapped.
- **Database tests:** use a scripted fake provider, covering retries, repair, the cost rows, RLS and append-only `llm_usage`, the allowlist audit, all agent outcomes, and the API.
- **Live test:** `tests/db/test_llm_live.py` makes one real OpenAI call. It runs only with a key and `IE_RUN_LIVE_LLM=1`.

## Not yet (Phase 5+)

- Multi-step planning and the analyst tools driven by the LLM.
- Conversation memory, a narrative answer, and charts.
