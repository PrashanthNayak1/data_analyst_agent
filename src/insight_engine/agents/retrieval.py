"""Data Retrieval agent (agent architecture §4.2): question -> ``QueryIntent`` -> answer.

The LLM makes one narrow decision: which metrics, dimensions, filters and
time window answer the question. It never writes SQL and never sees data
values; it sees only the names and labels of the semantic model the user may
query (data minimisation, agent architecture §7). Everything after that is
deterministic: pydantic validation, the semantic compiler, read-only execution,
evidence, and the quality caveats of the data used.

Failure behaviour:
- an intent that fails validation or is rejected by the compiler: the reason is
  fed back to the model **once**; a second failure ends the request;
- the model asks for clarification or says it cannot answer: returned as is;
- an empty result: answered, with "no data" (no retry loop);
- permission denied or a failed query: the request fails (never retried).
"""

from __future__ import annotations

import datetime as dt
import uuid
from collections.abc import Callable
from dataclasses import dataclass, field
from decimal import Decimal
from typing import Any, Literal

from pydantic import BaseModel, ValidationError
from sqlalchemy.orm import Session, sessionmaker

from insight_engine.agents.quality import QualityAssessment, QualityNode
from insight_engine.agents.registry import RETRIEVAL, ToolRegistry
from insight_engine.analytics.tools import Answer
from insight_engine.core.errors import QueryRejectedError
from insight_engine.core.ids import uuid7
from insight_engine.iam.context import SecurityContext
from insight_engine.llm.client import LLMClient
from insight_engine.llm.prompts import REPAIR, RETRIEVAL_INTENT
from insight_engine.llm.types import Message
from insight_engine.persistence.unit_of_work import UnitOfWork
from insight_engine.semantic.intent import QueryIntent, RelativeRange
from insight_engine.semantic.model import SemanticModel
from insight_engine.semantic.service import load_model

# ----------------------------------------------------------------------------- LLM output

Op = Literal[
    "eq", "ne", "gt", "gte", "lt", "lte", "in", "not_in", "between", "is_null", "is_not_null"
]
Grain = Literal["day", "week", "month", "quarter", "year"]


class DraftFilter(BaseModel):
    dimension: str
    op: Op
    values: list[str | float | bool]


class DraftTimeRange(BaseModel):
    start: str | None
    end: str | None
    relative: RelativeRange | None


class DraftOrder(BaseModel):
    field: str
    direction: Literal["asc", "desc"]


class IntentDraft(BaseModel):
    """What the model answers. Shaped for strict structured outputs (all fields present)."""

    decision: Literal["query", "clarify", "cannot_answer"]
    message: str | None
    metrics: list[str]
    dimensions: list[str]
    filters: list[DraftFilter]
    time_range: DraftTimeRange | None
    time_grain: Grain | None
    order_by: list[DraftOrder]
    limit: int | None


def _value(raw: str | float | bool) -> Any:
    if isinstance(raw, float) and raw.is_integer():
        return int(raw)
    return raw


def to_intent(draft: IntentDraft) -> QueryIntent:
    """Turn the draft into a validated ``QueryIntent`` (raises ``ValidationError``)."""
    filters = []
    for f in draft.filters:
        values = [_value(v) for v in f.values]
        if f.op in ("is_null", "is_not_null"):
            value: Any = None
        elif f.op in ("in", "not_in", "between"):
            value = values
        else:
            value = values[0] if len(values) == 1 else values  # several: let validation explain
        filters.append({"dimension": f.dimension, "op": f.op, "value": value})
    time_range = None
    if draft.time_range is not None:
        time_range = {k: v for k, v in draft.time_range.model_dump().items() if v is not None}
    return QueryIntent.model_validate(
        {
            "metrics": draft.metrics,
            "dimensions": draft.dimensions,
            "filters": filters,
            "time_range": time_range,
            "time_grain": draft.time_grain,
            "order_by": [o.model_dump() for o in draft.order_by],
            "limit": draft.limit,
        }
    )


def describe_model(model: SemanticModel) -> str:
    """The names and labels the model may use: no data values, no SQL, no table names."""
    lines = ["Metrics:"]
    for m in sorted(model.metrics.values(), key=lambda m: m.name):
        extra = ", ".join(x for x in (m.label, f"unit {m.unit}" if m.unit else None) if x)
        lines.append(f"- {m.name}" + (f" ({extra})" if extra else ""))
    lines.append("Dimensions:")
    for d in sorted(model.dimensions.values(), key=lambda d: d.name):
        lines.append(f"- {d.name}" + (f" ({d.label})" if d.label else ""))
    timed = sorted(e.name for e in model.entities.values() if e.time_column)
    lines.append(
        "Time: grains and ranges apply to the date of "
        + (", ".join(timed) if timed else "nothing (no time column is defined)")
    )
    return "\n".join(lines)


# ----------------------------------------------------------------------------- outcome


Status = Literal["answered", "needs_clarification", "cannot_answer", "failed"]


@dataclass(frozen=True)
class LLMSpend:
    calls: int = 0
    input_tokens: int = 0
    output_tokens: int = 0
    cost_usd: Decimal = Decimal(0)
    cost_known: bool = True


@dataclass(frozen=True)
class RetrievalOutcome:
    status: Status
    question: str
    message: str | None = None
    intent: QueryIntent | None = None
    answer: Answer | None = None
    quality: QualityAssessment | None = None
    model: str | None = None
    trace_id: uuid.UUID | None = None
    spend: LLMSpend = field(default_factory=LLMSpend)


class RetrievalAgent:
    def __init__(
        self,
        session_factory: sessionmaker[Session],
        llm: LLMClient,
        registry: ToolRegistry,
        quality: QualityNode,
        *,
        today: Callable[[], dt.date],
    ) -> None:
        self._session_factory = session_factory
        self._llm = llm
        self._registry = registry
        self._quality = quality
        self._today = today

    def answer(
        self, context: SecurityContext, question: str, *, run_id: uuid.UUID | None = None
    ) -> RetrievalOutcome:
        trace_id = uuid7()
        with UnitOfWork(self._session_factory, context.org_id) as uow:
            model = load_model(uow.session, context)
        if not model.metrics:
            return RetrievalOutcome(
                "cannot_answer",
                question,
                "No metrics are defined (or visible to you) yet, so there is nothing to query.",
                trace_id=trace_id,
            )
        values = {
            "today": self._today().isoformat(),
            "fiscal_start": str(model.fiscal_year_start_month),
            "model": describe_model(model),
            "question": question,
        }
        spend: list[LLMSpend] = []
        history: list[Message] = []
        seen: dict[str, str] = {}  # the exact model version that answered

        def outcome(status: Status, message: str | None, **kw: Any) -> RetrievalOutcome:
            return RetrievalOutcome(
                status,
                question,
                message,
                model=seen.get("model"),
                trace_id=trace_id,
                spend=_total(spend),
                **kw,
            )

        for repair in (False, True):
            result = self._llm.structured(
                context,
                prompt=RETRIEVAL_INTENT,
                values=values,
                output=IntentDraft,
                purpose="retrieval_intent",
                history=history,
                run_id=run_id,
                trace_id=trace_id,
            )
            seen["model"] = result.model
            st = result.stats
            spend.append(
                LLMSpend(st.calls, st.input_tokens, st.output_tokens, st.cost_usd, st.cost_known)
            )
            draft = result.value

            if draft.decision == "clarify":
                return outcome("needs_clarification", draft.message or "Please clarify.")
            if draft.decision == "cannot_answer":
                return outcome("cannot_answer", draft.message or "This cannot be answered.")
            try:
                intent = to_intent(draft)
                answer: Answer = self._registry.call(
                    context, RETRIEVAL, "run_query", intent.model_dump(mode="json")
                )
            except (ValidationError, QueryRejectedError) as exc:
                problem = _explain(exc)
                if repair:
                    return outcome("failed", f"Could not build a valid query: {problem}")
                history = [
                    Message("assistant", draft.model_dump_json()),
                    Message("user", REPAIR.format(problem=problem)),
                ]
                continue
            quality = self._quality.assess(context, answer.result.dataset_version_ids)
            # A total over no rows comes back as one row of nulls: that is "no data" too.
            empty = all(v is None for row in answer.result.rows for v in row)
            message = "No data matches this question." if empty else None
            return outcome("answered", message, intent=intent, answer=answer, quality=quality)
        raise AssertionError("unreachable")  # pragma: no cover


def _explain(exc: Exception) -> str:
    if isinstance(exc, ValidationError):
        return "; ".join(
            f"{'.'.join(str(p) for p in e['loc']) or 'intent'}: {e['msg']}" for e in exc.errors()
        )
    if isinstance(exc, QueryRejectedError):
        return exc.public_message
    return str(exc)  # pragma: no cover


def _total(parts: list[LLMSpend]) -> LLMSpend:
    return LLMSpend(
        calls=sum(p.calls for p in parts),
        input_tokens=sum(p.input_tokens for p in parts),
        output_tokens=sum(p.output_tokens for p in parts),
        cost_usd=sum((p.cost_usd for p in parts), Decimal(0)),
        cost_known=all(p.cost_known for p in parts),
    )
