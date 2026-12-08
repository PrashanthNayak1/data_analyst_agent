"""``LLMClient``: one structured LLM call, done reliably and accounted for.

For each ``structured(...)`` call:

1. render a versioned prompt (``llm.prompts``);
2. call the provider, retrying **transient** errors only (429, 5xx, timeouts)
   with exponential back-off, at most ``max_retries`` times;
3. parse the JSON answer into the pydantic output model; if that fails, send
   the validation error back **once** ("repair") and try again;
4. record **every** provider call in ``llm_usage`` (tokens, cost, latency,
   status), each in its own transaction, so failed calls are counted too;
5. log one ``llm_call`` event per attempt with a shared ``trace_id``.

Prompt and answer texts are never logged or stored: questions may contain
sensitive business data.
"""

from __future__ import annotations

import json
import time
import uuid
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from decimal import Decimal

from pydantic import BaseModel, ValidationError
from sqlalchemy.orm import Session, sessionmaker

from insight_engine.core.errors import ProviderError
from insight_engine.core.ids import uuid7
from insight_engine.core.logging import get_logger
from insight_engine.domain.enums import LLMCallStatus
from insight_engine.iam.context import SecurityContext
from insight_engine.llm.pricing import cost_usd
from insight_engine.llm.prompts import REPAIR, Prompt
from insight_engine.llm.schema import strict_schema
from insight_engine.llm.types import (
    Completion,
    LLMProvider,
    Message,
    PermanentProviderError,
    TransientProviderError,
)
from insight_engine.persistence.models import LLMUsage
from insight_engine.persistence.unit_of_work import UnitOfWork

log = get_logger(__name__)
MAX_ERROR = 500


@dataclass
class CallStats:
    """What one ``structured`` call (all its attempts) consumed."""

    trace_id: uuid.UUID
    calls: int = 0
    input_tokens: int = 0
    output_tokens: int = 0
    cost_usd: Decimal = Decimal(0)
    cost_known: bool = True
    usage_ids: list[uuid.UUID] = field(default_factory=list)


@dataclass(frozen=True)
class Structured[T: BaseModel]:
    value: T
    model: str
    stats: CallStats


@dataclass(frozen=True)
class LLMSettings:
    model: str
    max_output_tokens: int = 4_000
    timeout_seconds: float = 60.0
    max_retries: int = 2
    backoff_seconds: float = 1.0


class LLMClient:
    def __init__(
        self,
        provider: LLMProvider,
        session_factory: sessionmaker[Session],
        settings: LLMSettings,
        *,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        self._provider = provider
        self._session_factory = session_factory
        self._settings = settings
        self._sleep = sleep

    @property
    def model(self) -> str:
        return self._settings.model

    def structured[T: BaseModel](
        self,
        context: SecurityContext,
        *,
        prompt: Prompt,
        values: dict[str, str],
        output: type[T],
        purpose: str,
        history: Sequence[Message] = (),
        run_id: uuid.UUID | None = None,
        trace_id: uuid.UUID | None = None,
    ) -> Structured[T]:
        """Ask for an answer of type ``output``; raises ``ProviderError`` if none is usable.

        ``history`` is appended after the rendered prompt (used for agent-level repairs).
        """
        stats = CallStats(trace_id=trace_id or uuid7())
        messages = [*prompt.render(**values), *history]
        schema = strict_schema(output)
        record = _Recorder(self, context, prompt, purpose, run_id, stats)
        for repair in (False, True):
            completion = self._complete(messages, output.__name__, schema, record)
            try:
                value = output.model_validate(json.loads(completion.text))
            except (json.JSONDecodeError, ValidationError) as exc:
                problem = _problem(exc)
                record.write(completion, LLMCallStatus.INVALID_OUTPUT, error=problem)
                if repair:
                    raise ProviderError(
                        "The language model returned an unusable answer twice.",
                        detail=problem,
                    ) from None
                messages = [
                    *messages,
                    Message("assistant", completion.text),
                    Message("user", REPAIR.format(problem=problem)),
                ]
                continue
            record.write(completion, LLMCallStatus.SUCCEEDED)
            return Structured(value, completion.model, stats)
        raise AssertionError("unreachable")  # pragma: no cover

    def _complete(
        self,
        messages: Sequence[Message],
        schema_name: str,
        schema: dict[str, object],
        record: _Recorder,
    ) -> Completion:
        s = self._settings
        for attempt in range(s.max_retries + 1):
            started = time.perf_counter()
            try:
                completion = self._provider.complete(
                    messages,
                    model=s.model,
                    schema_name=schema_name,
                    json_schema=schema,
                    max_output_tokens=s.max_output_tokens,
                    timeout_seconds=s.timeout_seconds,
                )
            except TransientProviderError as exc:
                record.failed(str(exc), started)
                if attempt == s.max_retries:
                    raise ProviderError(
                        "The language model is unavailable right now; please try again.",
                        detail=str(exc),
                    ) from None
                self._sleep(s.backoff_seconds * 2**attempt)
                continue
            except PermanentProviderError as exc:
                record.failed(str(exc), started)
                raise ProviderError(
                    "The language model could not answer this request.", detail=str(exc)
                ) from None
            record.started = started
            if completion.finish_reason == "length":
                record.write(completion, LLMCallStatus.FAILED, error="output token limit reached")
                raise ProviderError(
                    "The language model's answer was cut off (token limit).",
                    detail="finish_reason=length",
                )
            return completion
        raise AssertionError("unreachable")  # pragma: no cover


def _problem(exc: Exception) -> str:
    if isinstance(exc, ValidationError):
        return "; ".join(
            f"{'.'.join(str(p) for p in e['loc']) or 'answer'}: {e['msg']}" for e in exc.errors()
        )[:MAX_ERROR]
    return f"not valid JSON ({exc})"[:MAX_ERROR]


class _Recorder:
    """Writes one ``llm_usage`` row per provider call and keeps the running totals."""

    def __init__(
        self,
        client: LLMClient,
        context: SecurityContext,
        prompt: Prompt,
        purpose: str,
        run_id: uuid.UUID | None,
        stats: CallStats,
    ) -> None:
        self._client = client
        self._context = context
        self._prompt = prompt
        self._purpose = purpose
        self._run_id = run_id
        self.stats = stats
        self.started = time.perf_counter()

    def failed(self, error: str, started: float) -> None:
        self.started = started
        self._insert(self._client.model, 0, 0, 0, None, LLMCallStatus.FAILED, error)

    def write(
        self, completion: Completion, status: LLMCallStatus, *, error: str | None = None
    ) -> None:
        u = completion.usage
        cost = cost_usd(completion.model, u)
        self._insert(
            completion.model,
            u.input_tokens,
            u.cached_input_tokens,
            u.output_tokens,
            cost,
            status,
            error,
        )

    def _insert(
        self,
        model: str,
        input_tokens: int,
        cached: int,
        output_tokens: int,
        cost: Decimal | None,
        status: LLMCallStatus,
        error: str | None,
    ) -> None:
        latency = round((time.perf_counter() - self.started) * 1000)
        st = self.stats
        st.calls += 1
        st.input_tokens += input_tokens
        st.output_tokens += output_tokens
        if cost is None and (input_tokens or output_tokens):
            st.cost_known = False
            log.warning("llm_price_unknown", model=model)
        st.cost_usd += cost or Decimal(0)
        record_id = uuid7()
        st.usage_ids.append(record_id)
        with UnitOfWork(self._client._session_factory, self._context.org_id) as uow:
            uow.session.add(
                LLMUsage(
                    id=record_id,
                    org_id=self._context.org_id,
                    user_id=self._context.user_id,
                    run_id=self._run_id,
                    trace_id=st.trace_id,
                    provider=self._client._provider.name,
                    model=model,
                    purpose=self._purpose,
                    prompt_name=self._prompt.name,
                    prompt_version=self._prompt.version,
                    prompt_sha256=self._prompt.sha256,
                    attempt=st.calls,
                    status=status.value,
                    input_tokens=input_tokens,
                    cached_input_tokens=cached,
                    output_tokens=output_tokens,
                    cost_usd=cost,
                    latency_ms=latency,
                    error=error[:MAX_ERROR] if error else None,
                )
            )
        log.info(
            "llm_call",
            trace_id=str(st.trace_id),
            purpose=self._purpose,
            prompt=f"{self._prompt.name}@v{self._prompt.version}",
            model=model,
            attempt=st.calls,
            status=status.value,
            input_tokens=input_tokens,
            output_tokens=output_tokens,
            cost_usd=str(cost) if cost is not None else None,
            latency_ms=latency,
        )
