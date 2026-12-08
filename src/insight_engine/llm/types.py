"""Provider-neutral types for LLM calls (D-07: our own thin adapter).

Agents depend on ``LLMProvider``, never on a vendor SDK, so tests run on a
scripted fake and a second provider can be added behind the same interface.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any, Literal, Protocol


@dataclass(frozen=True)
class Message:
    role: Literal["system", "user", "assistant"]
    content: str


@dataclass(frozen=True)
class Usage:
    input_tokens: int
    output_tokens: int
    cached_input_tokens: int = 0


@dataclass(frozen=True)
class Completion:
    text: str
    model: str  # the exact model version the provider reports
    usage: Usage
    finish_reason: str | None = None


class TransientProviderError(Exception):
    """Worth retrying: rate limits, timeouts, connection resets, 5xx."""


class PermanentProviderError(Exception):
    """Not worth retrying: bad request, authentication, refusal."""


class LLMProvider(Protocol):
    name: str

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
        """One call whose answer must be JSON matching ``json_schema``."""
        ...
