"""Phase 4 against real PostgreSQL, with a scripted fake model instead of OpenAI.

Covered here:

- ``LLMClient``: retries of transient errors, permanent errors, one repair of an
  unusable answer, the token-limit cut-off, and one ``llm_usage`` row (with cost)
  per provider call, tenant-isolated and append-only;
- the tool registry: allowlists, audited denials, parameter validation;
- the retrieval agent: answered (with evidence and caveats), no data,
  clarification, cannot answer, repair then success, repair failure, a dataset
  the user cannot see, an empty model;
- ``POST /api/v1/ask`` end to end, and the error when no key is configured.
"""

from __future__ import annotations

import json
import uuid
from collections.abc import Iterator, Sequence
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient
from pydantic import BaseModel
from sqlalchemy import Engine, text

from insight_engine.agents.quality import QualityNode
from insight_engine.agents.registry import (
    ANALYST,
    RETRIEVAL,
    AgentTool,
    SideEffect,
    ToolRegistry,
    default_registry,
)
from insight_engine.agents.retrieval import RetrievalAgent, describe_model
from insight_engine.analytics.tools import AnalysisService
from insight_engine.api.app import create_app
from insight_engine.catalog import service as catalog
from insight_engine.core.config import load_settings
from insight_engine.core.errors import (
    PermissionDeniedError,
    ProviderError,
    ValidationFailedError,
)
from insight_engine.domain.enums import DatasetPermissionLevel, OrgRole
from insight_engine.iam.context import SecurityContext
from insight_engine.llm.client import LLMClient, LLMSettings
from insight_engine.llm.pricing import cost_usd
from insight_engine.llm.prompts import RETRIEVAL_INTENT
from insight_engine.llm.types import (
    Completion,
    Message,
    PermanentProviderError,
    TransientProviderError,
    Usage,
)
from insight_engine.persistence.database import create_session_factory
from insight_engine.persistence.unit_of_work import UnitOfWork
from insight_engine.semantic.service import load_model
from tests.db.conftest import APP_URL, MIGRATOR_URL, QUERY_URL
from tests.db.semantic_world import TODAY, OrgFactory, World, add_member

MODEL = "gpt-5-mini-2025-08-07"
USAGE = Usage(input_tokens=1_000, output_tokens=200, cached_input_tokens=100)


class FakeProvider:
    """Plays back a script: each item is an answer (dict or raw text) or an exception."""

    name = "fake"

    def __init__(self, *script: Any, finish_reason: str = "stop") -> None:
        self.script = list(script)
        self.finish_reason = finish_reason
        self.requests: list[list[Message]] = []

    def complete(self, messages: Sequence[Message], **_: Any) -> Completion:
        self.requests.append(list(messages))
        item = self.script.pop(0)
        if isinstance(item, Exception):
            raise item
        body = item if isinstance(item, str) else json.dumps(item)
        return Completion(body, MODEL, USAGE, self.finish_reason)


def llm(world: World, provider: FakeProvider, sleeps: list[float] | None = None) -> LLMClient:
    return LLMClient(
        provider,
        world.factory,
        LLMSettings(model="gpt-5-mini", max_retries=2, backoff_seconds=0.5),
        sleep=(sleeps if sleeps is not None else []).append,
    )


def usage_rows(engine: Engine, org_id: uuid.UUID) -> list[dict[str, Any]]:
    with engine.connect() as conn:
        rows = conn.execute(
            text(
                "SELECT trace_id, provider, model, purpose, prompt_name, prompt_version, "
                "prompt_sha256, attempt, status, input_tokens, cached_input_tokens, "
                "output_tokens, cost_usd, error FROM app.llm_usage WHERE org_id = :org ORDER BY id"
            ),
            {"org": org_id},
        ).mappings()
        return [dict(r) for r in rows]


class Answer(BaseModel):
    value: int


def ask(client: LLMClient, world: World) -> Any:
    return client.structured(
        world.steward,
        prompt=RETRIEVAL_INTENT,
        values={"today": "2026-06-15", "fiscal_start": "1", "model": "-", "question": "q"},
        output=Answer,
        purpose="test",
    )


# ----------------------------------------------------------------------------- LLM client


def test_transient_errors_are_retried_and_every_call_is_recorded(
    world: World, migrator_engine: Engine
) -> None:
    sleeps: list[float] = []
    provider = FakeProvider(
        TransientProviderError("RateLimitError"),
        TransientProviderError("APITimeoutError"),
        {"value": 7},
    )
    result = ask(llm(world, provider, sleeps), world)
    assert result.value == Answer(value=7)
    assert result.model == MODEL
    assert sleeps == [0.5, 1.0]  # exponential back-off
    rows = usage_rows(migrator_engine, world.org.id)
    assert [(r["attempt"], r["status"]) for r in rows] == [
        (1, "failed"),
        (2, "failed"),
        (3, "succeeded"),
    ]
    assert {r["trace_id"] for r in rows} == {result.stats.trace_id}
    ok = rows[-1]
    assert (ok["provider"], ok["model"], ok["purpose"]) == ("fake", MODEL, "test")
    assert (ok["prompt_name"], ok["prompt_version"]) == ("retrieval_intent", 1)
    assert ok["prompt_sha256"] == RETRIEVAL_INTENT.sha256
    assert (ok["input_tokens"], ok["cached_input_tokens"], ok["output_tokens"]) == (1000, 100, 200)
    assert ok["cost_usd"] == cost_usd(MODEL, USAGE)
    assert rows[0]["error"] == "RateLimitError"
    assert result.stats.calls == 3
    assert result.stats.cost_usd == cost_usd(MODEL, USAGE)


def test_errors_that_do_not_go_away(world: World, migrator_engine: Engine) -> None:
    with pytest.raises(ProviderError, match="unavailable"):
        ask(llm(world, FakeProvider(*[TransientProviderError("down")] * 3)), world)
    with pytest.raises(ProviderError, match="could not answer"):
        ask(llm(world, FakeProvider(PermanentProviderError("AuthenticationError"))), world)
    with pytest.raises(ProviderError, match="cut off"):
        ask(llm(world, FakeProvider({"value": 1}, finish_reason="length")), world)
    statuses = [r["status"] for r in usage_rows(migrator_engine, world.org.id)]
    assert statuses == ["failed"] * 5  # 3 retries + 1 permanent + 1 cut off: never retried


def test_an_unusable_answer_is_repaired_once(world: World, migrator_engine: Engine) -> None:
    provider = FakeProvider("not json", {"value": 8})
    result = ask(llm(world, provider), world)
    assert result.value.value == 8
    # The second request carries the bad answer and the reason.
    assert provider.requests[1][-2] == Message("assistant", "not json")
    assert "not valid JSON" in provider.requests[1][-1].content
    statuses = [r["status"] for r in usage_rows(migrator_engine, world.org.id)]
    assert statuses == ["invalid_output", "succeeded"]
    provider = FakeProvider({"value": "x"}, {"value": 9})
    assert ask(llm(world, provider), world).value.value == 9
    assert "value: Input should be a valid integer" in provider.requests[1][-1].content


def test_two_unusable_answers_end_the_request(world: World) -> None:
    with pytest.raises(ProviderError, match="unusable answer twice") as raised:
        ask(llm(world, FakeProvider("[]", "{}")), world)
    assert "value: Field required" in str(raised.value.detail)


def test_llm_usage_is_tenant_isolated_and_append_only(
    world: World, make_org: OrgFactory, app_engine: Engine
) -> None:
    ask(llm(world, FakeProvider({"value": 1})), world)
    other = make_org()
    factory = create_session_factory(app_engine)
    with UnitOfWork(factory, other.id) as uow:
        assert uow.session.execute(text("SELECT count(*) FROM app.llm_usage")).scalar_one() == 0
    with UnitOfWork(factory, world.org.id) as uow:
        assert uow.session.execute(text("SELECT count(*) FROM app.llm_usage")).scalar_one() == 1
    for statement in ("UPDATE app.llm_usage SET model = 'x'", "DELETE FROM app.llm_usage"):
        with (
            pytest.raises(Exception, match="permission denied"),
            UnitOfWork(factory, world.org.id) as uow,
        ):
            uow.session.execute(text(statement))


# ----------------------------------------------------------------------------- tool registry


def test_registry_allowlists_and_validation(world: World, migrator_engine: Engine) -> None:
    registry = default_registry(world.factory, AnalysisService(world.factory, world.service))
    assert [t.name for t in registry.allowed(RETRIEVAL)] == ["run_query"]
    assert {t.name for t in registry.allowed(ANALYST)} == {
        "describe",
        "kpi",
        "compare",
        "rank",
        "pareto",
    }
    assert registry.allowed("nobody") == []

    with pytest.raises(PermissionDeniedError):
        registry.call(world.steward, RETRIEVAL, "kpi", {"metric": "revenue"})
    with pytest.raises(PermissionDeniedError):
        registry.call(world.steward, RETRIEVAL, "drop_everything", {})
    with migrator_engine.connect() as conn:
        denied = conn.execute(
            text(
                "SELECT target_id, details, actor_user_id FROM app.audit_events "
                "WHERE org_id = :org AND action = 'security.tool_call_denied' ORDER BY id"
            ),
            {"org": world.org.id},
        ).all()
    assert [(d[0], d[1]["agent"], d[2]) for d in denied] == [
        ("kpi", "retrieval", world.steward.user_id),
        ("drop_everything", "retrieval", world.steward.user_id),
    ]

    with pytest.raises(ValidationFailedError, match="Invalid parameters for run_query"):
        registry.call(world.steward, RETRIEVAL, "run_query", {"metrics": ["revenue"], "sql": "x"})
    answer = registry.call(world.steward, RETRIEVAL, "run_query", {"metrics": ["revenue"]})
    assert len(answer.result.rows) == 1
    kpi = registry.call(world.steward, ANALYST, "kpi", {"metric": "revenue"})
    assert kpi.evidence.kind == "tool"

    with pytest.raises(ValueError, match="unknown tools"):
        ToolRegistry(
            world.factory,
            [AgentTool("a", "", Answer, SideEffect.READ, lambda c, p: None)],
            {"x": frozenset({"a", "b"})},
        )


# ----------------------------------------------------------------------------- retrieval agent


def draft(**kw: Any) -> dict[str, Any]:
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
    return {**base, **kw}


def agent(world: World, provider: FakeProvider) -> RetrievalAgent:
    return RetrievalAgent(
        world.factory,
        llm(world, provider),
        default_registry(world.factory, AnalysisService(world.factory, world.service)),
        QualityNode(world.factory),
        today=lambda: TODAY,
    )


def test_a_question_is_answered_with_evidence_and_caveats(
    world: World, migrator_engine: Engine
) -> None:
    provider = FakeProvider(
        draft(
            dimensions=["region"],
            order_by=[{"field": "revenue", "direction": "desc"}],
            limit=2,
        )
    )
    outcome = agent(world, provider).answer(world.steward, "Top 2 regions by revenue?")
    assert outcome.status == "answered", outcome.message
    assert outcome.message is None
    assert outcome.intent is not None
    assert outcome.intent.limit == 2
    assert outcome.answer is not None
    result = outcome.answer.result
    assert [c.name for c in result.columns] == ["region", "revenue"]
    assert len(result.rows) == 2
    assert result.rows[0][1] >= result.rows[1][1]
    assert outcome.answer.evidence.query_audit_id == result.query_id
    assert outcome.quality is not None
    assert outcome.quality.all_certified is False
    assert {c.dataset for c in outcome.quality.caveats} <= {"orders", "customers"}
    assert outcome.model == MODEL
    assert (outcome.spend.calls, outcome.spend.input_tokens) == (1, 1000)
    assert outcome.spend.cost_usd == cost_usd(MODEL, USAGE)
    rows = usage_rows(migrator_engine, world.org.id)
    assert [(r["purpose"], r["trace_id"]) for r in rows] == [("retrieval_intent", outcome.trace_id)]

    # The model saw names and labels only: no data values, no tables, no SQL.
    # (The system prompt is fixed text; the user message carries everything variable.)
    sent = provider.requests[0][1].content
    assert "- revenue" in sent
    assert "- region" in sent
    assert "Top 2 regions by revenue?" in sent
    assert "Today is 2026-06-15" in sent
    schema, orders_table, _ = world.tables()
    for secret in ("North", "buyer1@example.test", orders_table, schema, "sum(amount)"):
        assert secret not in sent


def test_no_data_is_an_answer_too(world: World) -> None:
    provider = FakeProvider(
        draft(filters=[{"dimension": "status", "op": "eq", "values": ["no-such-status"]}])
    )
    outcome = agent(world, provider).answer(world.steward, "Revenue of unknown orders?")
    assert outcome.status == "answered"
    assert outcome.answer is not None
    assert [list(r) for r in outcome.answer.result.rows] == [[None]]  # a total over no rows
    assert outcome.message == "No data matches this question."


def test_clarify_and_cannot_answer_are_passed_on(world: World) -> None:
    asked = agent(
        world, FakeProvider(draft(decision="clarify", message="Gross or paid revenue?"))
    ).answer(world.steward, "How much did we make?")
    assert (asked.status, asked.message) == ("needs_clarification", "Gross or paid revenue?")
    assert asked.answer is None
    refused = agent(
        world, FakeProvider(draft(decision="cannot_answer", message="No weather data."))
    ).answer(world.steward, "Will it rain?")
    assert (refused.status, refused.message) == ("cannot_answer", "No weather data.")


def test_a_rejected_intent_is_repaired_once(world: World) -> None:
    provider = FakeProvider(draft(metrics=["profit"]), draft(metrics=["paid_revenue"]))
    outcome = agent(world, provider).answer(world.steward, "Paid revenue?")
    assert outcome.status == "answered"
    assert outcome.intent is not None
    assert outcome.intent.metrics == ["paid_revenue"]
    assert outcome.spend.calls == 2
    repair = provider.requests[1]
    assert repair[-2].role == "assistant"
    assert "profit" in repair[-1].content

    provider = FakeProvider(
        draft(filters=[{"dimension": "status", "op": "eq", "values": ["a", "b"]}]),
        draft(metrics=["Revenue!"]),
    )
    failed = agent(world, provider).answer(world.steward, "?")
    assert failed.status == "failed"
    assert failed.message is not None
    assert failed.message.startswith("Could not build a valid query")
    assert failed.answer is None
    assert "single value" in provider.requests[1][-1].content


def test_personal_data_filters_are_refused_by_the_compiler(world: World) -> None:
    bad = draft(filters=[{"dimension": "email", "op": "eq", "values": ["buyer1@example.test"]}])
    # Stewards may see personal data; analysts may not, so they may not filter on it either.
    outcome = agent(world, FakeProvider(bad, bad)).answer(world.analyst, "Revenue of buyer1?")
    assert outcome.status == "failed"
    assert "personal data" in (outcome.message or "")


@pytest.fixture
def admin(world: World, migrator_engine: Engine) -> Iterator[SecurityContext]:
    context = add_member(migrator_engine, world.org, OrgRole.ORG_ADMIN, "admin")
    yield context
    with migrator_engine.begin() as conn:
        conn.execute(
            text("DELETE FROM app.memberships WHERE user_id = :id"), {"id": context.user_id}
        )
        conn.execute(text("DELETE FROM app.users WHERE id = :id"), {"id": context.user_id})


def test_a_hidden_dataset_is_neither_described_nor_queried(
    world: World, admin: SecurityContext
) -> None:
    # Restricting customers to the analyst hides it (and its dimensions) from the steward.
    catalog.set_grant(
        world.factory, admin, world.customers_id, world.analyst.user_id,
        DatasetPermissionLevel.READER,
    )  # fmt: skip
    with UnitOfWork(world.factory, world.org.id) as uow:
        described = describe_model(load_model(uow.session, world.steward))
    assert "- revenue" in described
    assert "region" not in described
    assert "email" not in described

    by_region = draft(dimensions=["region"])
    provider = FakeProvider(by_region, by_region)
    outcome = agent(world, provider).answer(world.steward, "Revenue by region?")
    assert outcome.status == "failed"
    assert "- region" not in provider.requests[0][1].content


def test_an_empty_model_needs_no_llm_call(make_org: OrgFactory, app_engine: Engine) -> None:
    org = make_org()
    context = SecurityContext(org.id, org.slug, "org", org.user_id, org.email, OrgRole.ANALYST)
    factory = create_session_factory(app_engine)
    provider = FakeProvider()
    unused = RetrievalAgent(
        factory,
        LLMClient(provider, factory, LLMSettings(model="gpt-5-mini")),
        ToolRegistry(factory, [], {}),
        QualityNode(factory),
        today=lambda: TODAY,
    )
    outcome = unused.answer(context, "Revenue?")
    assert outcome.status == "cannot_answer"
    assert provider.requests == []


# ----------------------------------------------------------------------------- API


def client_for(tmp_path: Path, org_slug: str, email: str, *, key: str | None) -> TestClient:
    settings = load_settings(
        _env_file=None,
        environment="test",
        database_url=APP_URL,
        migration_database_url=MIGRATOR_URL,
        query_database_url=QUERY_URL,
        openai_api_key=key,
        dev_identity_enabled=True,
        dev_org_slug=org_slug,
        dev_user_email=email,
        storage_dir=str(tmp_path / "storage"),
    )
    return TestClient(create_app(settings), raise_server_exceptions=False)


def test_ask_api(world: World, tmp_path: Path) -> None:
    slug, email = world.org.slug, world.steward.email
    with (
        client_for(tmp_path, slug, email, key="sk-test-not-used") as client,
        client_for(tmp_path, slug, email, key=None) as unconfigured,
    ):
        state = client.app.state  # type: ignore[attr-defined]
        assert isinstance(state.retrieval, RetrievalAgent)  # built from the settings
        provider = FakeProvider(draft(dimensions=["status"]))
        state.retrieval = RetrievalAgent(
            state.session_factory,
            LLMClient(provider, state.session_factory, LLMSettings(model="gpt-5-mini")),
            default_registry(state.session_factory, state.analysis),
            QualityNode(state.session_factory),
            today=lambda: TODAY,
        )
        response = client.post("/api/v1/ask", json={"question": "Revenue by status?"})
        assert response.status_code == 200, response.text
        body = response.json()
        assert body["status"] == "answered"
        assert [c["name"] for c in body["columns"]] == ["status", "revenue"]
        assert len(body["rows"]) == 3
        assert body["intent"] == {"metrics": ["revenue"], "dimensions": ["status"]}
        assert body["llm"]["model"] == MODEL
        assert body["llm"]["calls"] == 1
        assert body["llm"]["cost_usd"] is not None
        assert body["data_certified"] is False
        record = client.get(f"/api/v1/evidence/{body['evidence_id']}")
        assert record.status_code == 200
        assert record.json()["outputs"]["rows"] == body["rows"]

        assert client.post("/api/v1/ask", json={"question": "?"}).status_code == 422
        missing = unconfigured.post("/api/v1/ask", json={"question": "Revenue by status?"})
        assert missing.json()["code"] == "configuration_error"
