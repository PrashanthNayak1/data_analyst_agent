"""Phase 4 unit tests: pricing, strict schemas, prompts, intent drafts, OpenAI error mapping."""

from __future__ import annotations

import json
from decimal import Decimal
from types import SimpleNamespace
from typing import Any

import httpx
import openai
import pytest
from pydantic import BaseModel, ValidationError

from insight_engine.agents.retrieval import (
    DraftFilter,
    DraftOrder,
    DraftTimeRange,
    IntentDraft,
    to_intent,
)
from insight_engine.llm.openai_provider import OpenAIProvider
from insight_engine.llm.pricing import cost_usd, price_for
from insight_engine.llm.prompts import PROMPTS, RETRIEVAL_INTENT
from insight_engine.llm.schema import strict_schema
from insight_engine.llm.types import (
    Message,
    PermanentProviderError,
    TransientProviderError,
    Usage,
)

# ----------------------------------------------------------------------------- pricing


def test_price_lookup_matches_names_and_dated_snapshots() -> None:
    assert price_for("gpt-5-mini") is not None
    assert price_for("gpt-5-mini-2025-08-07") == price_for("gpt-5-mini")
    assert price_for("gpt-5-2025-08-07") == price_for("gpt-5")  # not gpt-5-mini's price
    assert price_for("gpt-5-mini-preview") is None  # a suffix that is not a date
    assert price_for("some-other-model") is None


def test_cost_counts_cached_tokens_at_the_cached_price() -> None:
    # gpt-5-mini: 0.25 input, 0.025 cached input, 2.00 output (USD per 1M tokens).
    usage = Usage(input_tokens=1_000_000, output_tokens=500_000, cached_input_tokens=400_000)
    assert cost_usd("gpt-5-mini", usage) == Decimal("0.15") + Decimal("0.01") + Decimal("1.00")
    assert cost_usd("gpt-5-mini", Usage(1_001, 57)) == Decimal("0.000364")  # 0.00036425, 6 dp
    assert cost_usd("unknown", Usage(10, 10)) is None


# ----------------------------------------------------------------------------- schema


class _Inner(BaseModel):
    title: str  # a field may be called "title": it must survive
    note: str | None = None


class _Outer(BaseModel):
    """Docs."""

    items: list[_Inner]
    count: int = 3


def _objects(node: Any) -> list[dict[str, Any]]:
    found = []
    if isinstance(node, dict):
        if node.get("type") == "object":
            found.append(node)
        for value in node.values():
            found.extend(_objects(value))
    elif isinstance(node, list):
        for value in node:
            found.extend(_objects(value))
    return found


def test_strict_schema_requires_everything_and_drops_defaults() -> None:
    schema = strict_schema(_Outer)
    text = json.dumps(schema)
    assert '"default"' not in text
    objects = _objects(schema)
    assert len(objects) == 2
    for obj in objects:
        assert obj["additionalProperties"] is False
        assert obj["required"] == list(obj["properties"])
    assert "title" in schema["$defs"]["_Inner"]["properties"]
    assert "title" not in schema  # the model's own title is dropped


def test_strict_schema_of_the_intent_draft_has_no_open_objects() -> None:
    for obj in _objects(strict_schema(IntentDraft)):
        assert obj["additionalProperties"] is False


# ----------------------------------------------------------------------------- prompts


def test_prompt_hash_is_pinned_so_a_wording_change_needs_a_new_version() -> None:
    # Changed the prompt? Bump RETRIEVAL_INTENT.version, then update this hash.
    assert (RETRIEVAL_INTENT.name, RETRIEVAL_INTENT.version) == ("retrieval_intent", 1)
    assert RETRIEVAL_INTENT.sha256 == (
        "1ca476ac49dba310e751a3295619721feb9e8788f45e9fd1f74ef9299a83a716"
    )
    assert PROMPTS["retrieval_intent"] is RETRIEVAL_INTENT


def test_prompt_renders_the_question_as_marked_data() -> None:
    messages = RETRIEVAL_INTENT.render(
        today="2026-06-15", fiscal_start="4", model="Metrics:\n- revenue", question="Q {x}"
    )
    assert [m.role for m in messages] == ["system", "user"]
    assert "<question>\nQ {x}\n</question>" in messages[1].content  # braces kept verbatim
    assert "Today is 2026-06-15. The fiscal year starts in month 4." in messages[1].content


# ----------------------------------------------------------------------------- drafts


def _draft(**kw: Any) -> IntentDraft:
    base: dict[str, Any] = {
        "decision": "query",
        "message": None,
        "metrics": ["revenue"],
        "dimensions": [],
        "filters": [],
        "time_range": None,
        "time_grain": None,
        "order_by": [],
        "limit": None,
    }
    return IntentDraft(**{**base, **kw})


def test_draft_becomes_a_query_intent() -> None:
    intent = to_intent(
        _draft(
            dimensions=["region"],
            filters=[
                DraftFilter(dimension="region", op="eq", values=["North"]),
                DraftFilter(dimension="qty", op="between", values=[1.0, 3.0]),
                DraftFilter(dimension="channel", op="is_null", values=[]),
                DraftFilter(dimension="status", op="in", values=["paid"]),
            ],
            time_range=DraftTimeRange(start=None, end=None, relative="last_quarter"),
            time_grain="month",
            order_by=[DraftOrder(field="revenue", direction="desc")],
            limit=5,
        )
    )
    assert [(f.dimension, f.op, f.value) for f in intent.filters] == [
        ("region", "eq", "North"),
        ("qty", "between", [1, 3]),  # whole floats become integers
        ("channel", "is_null", None),
        ("status", "in", ["paid"]),
    ]
    assert intent.time_range is not None
    assert intent.time_range.relative == "last_quarter"
    assert intent.limit == 5


def test_invalid_drafts_raise_validation_errors() -> None:
    for bad in (
        _draft(metrics=[]),
        _draft(metrics=["Revenue; drop table"]),
        _draft(filters=[DraftFilter(dimension="region", op="eq", values=["a", "b"])]),
        _draft(time_range=DraftTimeRange(start="2026-02-30", end=None, relative=None)),
    ):
        with pytest.raises(ValidationError):
            to_intent(bad)


# ----------------------------------------------------------------------------- OpenAI adapter


class _Completions:
    def __init__(self, outcome: Any) -> None:
        self.outcome = outcome
        self.requests: list[dict[str, Any]] = []

    def create(self, **request: Any) -> Any:
        self.requests.append(request)
        if isinstance(self.outcome, Exception):
            raise self.outcome
        return self.outcome


def _provider(outcome: Any, effort: str = "low") -> tuple[OpenAIProvider, _Completions]:
    completions = _Completions(outcome)
    client = SimpleNamespace(chat=SimpleNamespace(completions=completions))
    return OpenAIProvider("sk-test", reasoning_effort=effort, client=client), completions


def _response(content: str = '{"a": 1}', refusal: str | None = None, cached: int = 7) -> Any:
    return SimpleNamespace(
        model="gpt-5-mini-2025-08-07",
        choices=[
            SimpleNamespace(
                message=SimpleNamespace(content=content, refusal=refusal), finish_reason="stop"
            )
        ],
        usage=SimpleNamespace(
            prompt_tokens=120,
            completion_tokens=30,
            prompt_tokens_details=SimpleNamespace(cached_tokens=cached),
        ),
    )


def _call(provider: OpenAIProvider) -> Any:
    return provider.complete(
        [Message("system", "s"), Message("user", "u")],
        model="gpt-5-mini",
        schema_name="Answer",
        json_schema={"type": "object"},
        max_output_tokens=100,
        timeout_seconds=5,
    )


def test_openai_request_and_response_mapping() -> None:
    provider, completions = _provider(_response())
    completion = _call(provider)
    assert completion.text == '{"a": 1}'
    assert completion.model == "gpt-5-mini-2025-08-07"
    assert completion.usage == Usage(120, 30, 7)
    assert completion.finish_reason == "stop"
    request = completions.requests[0]
    assert request["response_format"]["json_schema"]["strict"] is True
    assert request["response_format"]["json_schema"]["name"] == "Answer"
    assert request["reasoning_effort"] == "low"
    assert request["max_completion_tokens"] == 100
    assert request["messages"][1] == {"role": "user", "content": "u"}

    provider, completions = _provider(_response(), effort="none")
    _call(provider)
    assert "reasoning_effort" not in completions.requests[0]


_REQUEST = httpx.Request("POST", "https://api.openai.test/v1/chat/completions")


def _status(cls: type[openai.APIStatusError], code: int) -> openai.APIStatusError:
    return cls("boom", response=httpx.Response(code, request=_REQUEST), body=None)


@pytest.mark.parametrize(
    "error",
    [
        openai.APITimeoutError(request=_REQUEST),
        openai.APIConnectionError(request=_REQUEST),
        _status(openai.RateLimitError, 429),
        _status(openai.InternalServerError, 503),
    ],
)
def test_transient_openai_errors(error: Exception) -> None:
    provider, _ = _provider(error)
    with pytest.raises(TransientProviderError):
        _call(provider)


@pytest.mark.parametrize(
    "error",
    [
        _status(openai.AuthenticationError, 401),
        _status(openai.BadRequestError, 400),
        openai.OpenAIError("no key"),
    ],
)
def test_permanent_openai_errors(error: Exception) -> None:
    provider, _ = _provider(error)
    with pytest.raises(PermanentProviderError) as raised:
        _call(provider)
    assert "sk-test" not in str(raised.value)


def test_a_refusal_is_a_permanent_error() -> None:
    provider, _ = _provider(_response(content="", refusal="I can't help with that."))
    with pytest.raises(PermanentProviderError, match="refused"):
        _call(provider)
