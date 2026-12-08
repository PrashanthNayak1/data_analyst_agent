"""OpenAI behind ``LLMProvider`` (D-07, D-16), using the official SDK.

- Structured outputs in strict mode: the answer always parses against the schema.
- The SDK's own retries are switched off (``max_retries=0``): ``LLMClient``
  retries, so every attempt is visible in ``llm_usage`` and the logs.
- SDK errors become ``TransientProviderError`` (retry) or ``PermanentProviderError``.
- ``reasoning_effort`` is sent only to reasoning models (setting it to "none" omits it).
"""

from __future__ import annotations

from collections.abc import Sequence
from typing import Any

import openai

from insight_engine.llm.types import (
    Completion,
    Message,
    PermanentProviderError,
    TransientProviderError,
    Usage,
)

_TRANSIENT = (
    openai.APITimeoutError,
    openai.APIConnectionError,
    openai.RateLimitError,
    openai.InternalServerError,
)


class OpenAIProvider:
    name = "openai"

    def __init__(
        self, api_key: str, *, reasoning_effort: str = "low", client: Any | None = None
    ) -> None:
        self._client = client or openai.OpenAI(api_key=api_key, max_retries=0)
        self._reasoning_effort = reasoning_effort

    def complete(
        self,
        messages: Sequence[Message],
        *,
        model: str,
        schema_name: str,
        json_schema: dict[str, Any],
        max_output_tokens: int,
        timeout_seconds: float,
    ) -> Completion:
        # Built as a plain dict: the SDK's TypedDict overloads cannot follow our schema dict.
        request: dict[str, Any] = {
            "model": model,
            "messages": [{"role": m.role, "content": m.content} for m in messages],
            "response_format": {
                "type": "json_schema",
                "json_schema": {"name": schema_name, "schema": json_schema, "strict": True},
            },
            "max_completion_tokens": max_output_tokens,
            "timeout": timeout_seconds,
        }
        if self._reasoning_effort != "none":
            request["reasoning_effort"] = self._reasoning_effort
        try:
            response = self._client.chat.completions.create(**request)
        except _TRANSIENT as exc:
            raise TransientProviderError(f"{type(exc).__name__}: {exc}") from exc
        except openai.APIStatusError as exc:
            if exc.status_code >= 500:  # pragma: no cover - InternalServerError covers these
                raise TransientProviderError(f"HTTP {exc.status_code}") from exc
            raise PermanentProviderError(f"{type(exc).__name__} (HTTP {exc.status_code})") from exc
        except openai.OpenAIError as exc:
            raise PermanentProviderError(type(exc).__name__) from exc

        choice = response.choices[0]
        if getattr(choice.message, "refusal", None):
            raise PermanentProviderError("The model refused to answer.")
        usage = response.usage
        cached = 0
        if usage is not None and usage.prompt_tokens_details is not None:
            cached = usage.prompt_tokens_details.cached_tokens or 0
        return Completion(
            text=choice.message.content or "",
            model=response.model,
            usage=Usage(
                input_tokens=usage.prompt_tokens if usage else 0,
                output_tokens=usage.completion_tokens if usage else 0,
                cached_input_tokens=cached,
            ),
            finish_reason=choice.finish_reason,
        )
