"""Phase 3c against real PostgreSQL: tools, evidence records and the API.

Exit criteria checked here (docs/planning/phase-03-proposal.md section 4):

- 100 % of returned query and tool results write exactly one evidence record
  (a wrapper check over every registered tool), and failures write none;
- tool outputs equal values computed by hand from hand-written SQL;
- org A's metrics, datasets and evidence are invisible to org B through the API.
"""

from __future__ import annotations

import datetime as dt
import statistics
import uuid
from collections import Counter
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import Engine, text

from insight_engine.analytics import evidence
from insight_engine.analytics.kpi import last_complete_period
from insight_engine.analytics.tools import TOOLS, AnalysisService
from insight_engine.api.app import create_app
from insight_engine.catalog import service as catalog
from insight_engine.core.config import load_settings
from insight_engine.core.errors import (
    NotFoundError,
    QueryRejectedError,
    ValidationFailedError,
)
from insight_engine.domain.enums import DatasetPermissionLevel, OrgRole, TimeGrain
from insight_engine.iam.context import SecurityContext
from insight_engine.persistence.unit_of_work import UnitOfWork
from insight_engine.semantic import service as semantic
from insight_engine.semantic.query import QueryService
from insight_engine.semantic.service import MetricDefinition
from insight_engine.sql_safety.execution import ExecutionLimits
from tests.db.conftest import APP_URL, MIGRATOR_URL, QUERY_URL
from tests.db.semantic_world import TODAY, OrgFactory, World, add_member, oracle


@pytest.fixture
def analysis(world: World) -> AnalysisService:
    return AnalysisService(world.factory, world.service)


@pytest.fixture
def admin(world: World, migrator_engine: Engine) -> Iterator[SecurityContext]:
    context = add_member(migrator_engine, world.org, OrgRole.ORG_ADMIN, "admin")
    yield context
    with migrator_engine.begin() as conn:
        conn.execute(
            text("DELETE FROM app.memberships WHERE user_id = :id"), {"id": context.user_id}
        )
        conn.execute(text("DELETE FROM app.users WHERE id = :id"), {"id": context.user_id})


def evidence_ids(engine: Engine, org_id: uuid.UUID) -> list[uuid.UUID]:
    with engine.connect() as conn:
        return list(
            conn.execute(
                text("SELECT id FROM app.evidence_records WHERE org_id = :org ORDER BY id"),
                {"org": org_id},
            ).scalars()
        )


def total(w: World, where: str) -> float | None:
    """Hand-written SQL: revenue over orders matching ``where``."""
    value = oracle(w, f"SELECT sum(o.amount) FROM {{o}} o WHERE {where}")[0][0]  # noqa: S608
    return None if value is None else float(value)


def month(start: str, end: str) -> str:
    return f"o.order_date >= '{start}' AND o.order_date < '{end}'"


def by_group(w: World, column: str, source: str = "FROM {o} o") -> dict[Any, float]:
    rows = oracle(w, f"SELECT {column}, sum(o.amount) {source} GROUP BY 1")
    return {label: float(value) for label, value in rows}


JOINED = "FROM {o} o LEFT JOIN {c} c ON c.customer_id = o.customer_id"


# ----------------------------------------------------------------------------- evidence


def test_every_result_writes_exactly_one_evidence_record(
    world: World, analysis: AnalysisService, migrator_engine: Engine
) -> None:
    st = world.steward
    calls: dict[str, Callable[[], Any]] = {
        "query": lambda: analysis.query(st, {"metrics": ["revenue"], "dimensions": ["status"]}),
        "describe": lambda: analysis.run_tool(
            st, "describe", {"metric": "revenue", "dimensions": ["region"]}
        ),
        "kpi": lambda: analysis.run_tool(st, "kpi", {"metric": "revenue"}),
        "compare": lambda: analysis.run_tool(
            st, "compare", {"metric": "revenue", "dimension": "status"}
        ),
        "rank": lambda: analysis.run_tool(st, "rank", {"metric": "revenue", "dimension": "region"}),
        "pareto": lambda: analysis.run_tool(
            st, "pareto", {"metric": "revenue", "dimension": "segment"}
        ),
    }
    assert set(calls) - {"query"} == set(TOOLS)  # the check covers every registered tool
    for name, call in calls.items():
        before = evidence_ids(migrator_engine, world.org.id)
        answer = call()
        after = evidence_ids(migrator_engine, world.org.id)
        assert len(after) == len(before) + 1, name
        assert after[-1] == answer.evidence.id, name
        record = answer.evidence
        assert record.query_audit_id == answer.result.query_id
        assert record.dataset_version_ids, name
        assert record.metric_version_ids, name
        assert len(record.result_hash) == 64
        assert record.name == name
        assert record.kind == ("query" if name == "query" else "tool")
        if name != "query":
            assert record.method["function"] == TOOLS[name].function
            assert record.method["query"]["sql_hash"] == answer.result.sql_hash

    # Failures return nothing, so they write no evidence.
    small = AnalysisService(
        world.factory,
        QueryService(world.factory, QUERY_URL, ExecutionLimits(10_000, 2), today=lambda: TODAY),
    )
    before = evidence_ids(migrator_engine, world.org.id)
    for failing, error in (
        (lambda: analysis.run_tool(st, "nope", {}), NotFoundError),
        (
            lambda: analysis.run_tool(st, "kpi", {"metric": "revenue", "x": 1}),
            ValidationFailedError,
        ),
        (
            lambda: analysis.run_tool(st, "rank", {"metric": "nothing", "dimension": "status"}),
            QueryRejectedError,
        ),
        (lambda: analysis.query(st, {"metrics": ["nothing"]}), QueryRejectedError),
        (
            lambda: analysis.run_tool(
                st, "compare", {"metric": "revenue", "dimension": "status", "baseline": "lost"}
            ),
            ValidationFailedError,
        ),
        # Three statuses but a two-row cap: a share of a partial result would be wrong.
        (
            lambda: small.run_tool(st, "pareto", {"metric": "revenue", "dimension": "status"}),
            QueryRejectedError,
        ),
    ):
        with pytest.raises(error):
            failing()
    assert evidence_ids(migrator_engine, world.org.id) == before


def test_tool_outputs_match_hand_computed_values(world: World, analysis: AnalysisService) -> None:
    st = world.steward

    # KPI for March 2026: the month, the month before and the same month a year earlier.
    kpi = analysis.run_tool(st, "kpi", {"metric": "revenue", "period": "2026-03-15"}).output
    march = total(world, month("2026-03-01", "2026-04-01"))
    february = total(world, month("2026-02-01", "2026-03-01"))
    march_ago = total(world, month("2025-03-01", "2025-04-01"))
    assert march is not None
    assert february is not None
    assert march_ago is not None
    assert (kpi["period"], kpi["previous_period"], kpi["year_ago_period"]) == (
        "2026-03-01",
        "2026-02-01",
        "2025-03-01",
    )
    assert kpi["value"] == pytest.approx(march)
    assert kpi["period_over_period"]["percent"] == pytest.approx((march - february) / february)
    assert kpi["year_over_year"]["percent"] == pytest.approx((march - march_ago) / march_ago)

    # Default period: the last complete month before "today" (2026-06-15).
    default = analysis.run_tool(st, "kpi", {"metric": "revenue"}).output
    assert default["period"] == "2026-05-01"
    assert default["value"] == pytest.approx(total(world, month("2026-05-01", "2026-06-01")))
    # A period with no orders at all is missing, not zero (data ends in October 2026).
    empty = analysis.run_tool(st, "kpi", {"metric": "revenue", "period": "2026-12-01"}).output
    assert (empty["value"], empty["period_over_period"]["status"]) == (None, "missing_current")

    # Fiscal quarters (year from April): Q1 FY2026 = April-June 2026.
    semantic.set_fiscal_year_start(world.factory, st, 4)
    fiscal = analysis.run_tool(
        st, "kpi", {"metric": "revenue", "time_grain": "quarter", "period": "2026-05-10"}
    ).output
    q1 = total(world, month("2026-04-01", "2026-07-01"))
    q4 = total(world, month("2026-01-01", "2026-04-01"))
    assert q1 is not None
    assert q4 is not None
    assert (fiscal["period"], fiscal["value"]) == ("2026-04-01", pytest.approx(q1))
    assert fiscal["period_over_period"]["percent"] == pytest.approx((q1 - q4) / q4)

    # Compare statuses against "paid".
    groups = by_group(world, "o.status")
    out = analysis.run_tool(
        st, "compare", {"metric": "revenue", "dimension": "status", "baseline": "paid"}
    ).output
    assert out["total"] == pytest.approx(sum(groups.values()))
    for segment in out["segments"]:
        value = groups[segment["label"]]
        assert segment["value"] == pytest.approx(value)
        assert segment["share"] == pytest.approx(value / sum(groups.values()))
        assert segment["versus"]["absolute"] == pytest.approx(value - groups["paid"])

    # Top two regions (orders without a customer or region form the NULL group).
    regions = by_group(world, "c.region", JOINED)
    out = analysis.run_tool(st, "rank", {"metric": "revenue", "dimension": "region", "n": 2}).output
    expected = sorted(regions.items(), key=lambda kv: -kv[1])[:2]
    assert [(i["label"], i["value"]) for i in out["items"]] == [
        (label, pytest.approx(value)) for label, value in expected
    ]
    assert out["considered"] == len(regions)

    # Pareto over channels.
    channels = by_group(world, "o.channel")
    out = analysis.run_tool(
        st, "pareto", {"metric": "revenue", "dimension": "channel", "threshold": 0.5}
    ).output
    ordered = sorted(channels.values(), reverse=True)
    running, needed = 0.0, 0
    for value in ordered:
        if running / sum(ordered) >= 0.5:
            break
        running += value
        needed += 1
    assert out["vital_few_count"] == needed
    assert out["vital_few_value_share"] == pytest.approx(running / sum(ordered))

    # Describe revenue per segment.
    segments = by_group(world, "c.segment", JOINED)
    out = analysis.run_tool(st, "describe", {"metric": "revenue", "dimensions": ["segment"]}).output
    assert out["count"] == len(segments)
    assert out["mean"] == pytest.approx(statistics.fmean(segments.values()))
    assert out["median"] == pytest.approx(statistics.median(segments.values()))


def test_evidence_is_reproducible_and_versioned(world: World, analysis: AnalysisService) -> None:
    params = {"metric": "revenue", "dimension": "status"}
    first = analysis.run_tool(world.steward, "compare", params)
    again = analysis.run_tool(world.steward, "compare", params)
    assert first.evidence.id != again.evidence.id
    assert first.evidence.result_hash == again.evidence.result_hash  # same inputs, same result
    assert first.evidence.inputs == again.evidence.inputs

    semantic.update_metric(
        world.factory,
        world.steward,
        "revenue",
        MetricDefinition(expression="sum(amount)", entity="orders", filter="status <> 'refunded'"),
    )
    changed = analysis.run_tool(world.steward, "compare", params)
    assert changed.evidence.metric_version_ids != first.evidence.metric_version_ids
    assert changed.evidence.result_hash != first.evidence.result_hash


def test_evidence_visibility_and_lineage(
    world: World, analysis: AnalysisService, admin: SecurityContext, migrator_engine: Engine
) -> None:
    by_region = analysis.run_tool(
        world.steward, "compare", {"metric": "revenue", "dimension": "region"}
    ).evidence
    by_status = analysis.query(
        world.steward, {"metrics": ["order_count"], "dimensions": ["status"]}
    ).evidence

    record, audit = evidence.get(world.factory, world.steward, by_region.id)
    assert record.outputs["dimension"] == "region"
    assert audit is not None
    assert audit.sql_text is not None
    assert audit.sql_hash == record.method["query"]["sql_hash"]
    assert evidence.get(world.factory, admin, by_region.id)[0].id == by_region.id
    with pytest.raises(NotFoundError):  # another analyst's evidence
        evidence.get(world.factory, world.analyst, by_region.id)
    assert [r.id for r in evidence.list_recent(world.factory, world.steward)] == [
        by_status.id,
        by_region.id,
    ]
    assert evidence.list_recent(world.factory, world.analyst) == []

    graph = evidence.lineage(world.factory, world.steward, by_region.id)
    kinds = Counter(n.type for n in graph.nodes)
    assert (kinds["evidence"], kinds["dataset_version"], kinds["metric_version"]) == (1, 2, 1)
    assert kinds["data_source"] >= 1
    labels = {n.label for n in graph.nodes}
    assert {"orders version 1", "customers version 1", "revenue version 1"} <= labels
    # The dataset's own lineage now shows what was computed from it.
    dataset_graph = catalog.dataset_lineage(world.factory, world.steward, world.orders_id)
    assert ("evidence", by_region.id) in {(e.to_type, e.to_id) for e in dataset_graph.edges}

    # Losing access to one dataset hides every record that used it.
    catalog.set_grant(
        world.factory,
        admin,
        world.customers_id,
        world.analyst.user_id,
        DatasetPermissionLevel.READER,
    )
    with pytest.raises(NotFoundError):
        evidence.get(world.factory, world.steward, by_region.id)
    with pytest.raises(NotFoundError):
        evidence.lineage(world.factory, world.steward, by_region.id)
    assert evidence.get(world.factory, world.steward, by_status.id)[0].id == by_status.id

    # Append-only: the application role cannot rewrite history.
    with (
        pytest.raises(Exception, match="permission denied"),
        UnitOfWork(world.factory, world.org.id) as uow,
    ):
        uow.session.execute(text("UPDATE app.evidence_records SET result_hash = 'x'"))
    with migrator_engine.connect() as conn:
        assert (
            conn.execute(
                text("SELECT count(*) FROM app.evidence_records WHERE result_hash = 'x'")
            ).scalar_one()
            == 0
        )


# ----------------------------------------------------------------------------- API


def client_for(tmp_path: Path, org_slug: str, email: str, *, queries: bool = True) -> TestClient:
    settings = load_settings(
        _env_file=None,
        environment="test",
        database_url=APP_URL,
        migration_database_url=MIGRATOR_URL,
        query_database_url=QUERY_URL if queries else None,
        dev_identity_enabled=True,
        dev_org_slug=org_slug,
        dev_user_email=email,
        storage_dir=str(tmp_path / "storage"),
    )
    return TestClient(create_app(settings), raise_server_exceptions=False)


def test_analysis_api(world: World, make_org: OrgFactory, tmp_path: Path) -> None:
    other = make_org(role=OrgRole.DATA_STEWARD)
    slug = world.org.slug
    with (
        client_for(tmp_path, slug, world.steward.email) as steward,
        client_for(tmp_path, slug, world.analyst.email) as analyst,
        client_for(tmp_path, other.slug, other.email) as outsider,
        client_for(tmp_path, slug, world.steward.email, queries=False) as unconfigured,
    ):
        # The model, as the caller may see it.
        model = steward.get("/api/v1/semantic/model").json()
        assert {m["name"] for m in model["metrics"]} >= {"revenue", "avg_price"}
        assert {e["name"] for e in model["entities"]} == {"orders", "customers"}
        assert next(d for d in model["dimensions"] if d["name"] == "email")["pii"] is True

        # Define, version and list a metric.
        created = steward.post(
            "/api/v1/semantic/metrics",
            json={"name": "aov", "kind": "derived", "expression": "revenue / order_count"},
        )
        assert created.status_code == 201, created.text
        assert created.json()["version_no"] == 1
        same = steward.put(
            "/api/v1/semantic/metrics/aov",
            json={"kind": "derived", "expression": "revenue  /  order_count"},
        )
        assert same.json()["version_no"] == 1  # same meaning: no new version
        changed = steward.put(
            "/api/v1/semantic/metrics/aov",
            json={"kind": "derived", "expression": "revenue / buyers", "unit": "EUR"},
        )
        assert changed.status_code == 200, changed.text
        assert changed.json()["version_no"] == 2
        versions = steward.get("/api/v1/semantic/metrics/aov/versions").json()
        assert [v["version_no"] for v in versions] == [1, 2]
        for path, body in (
            ("/api/v1/semantic/dimensions", {"entity": "orders", "name": "s2", "column": "status"}),
            (
                "/api/v1/semantic/entities",
                {"dataset_id": str(world.orders_id), "name": "x", "primary_key": "order_id"},
            ),
        ):
            assert analyst.post(path, json=body).status_code == 403
        assert (
            steward.put(
                "/api/v1/semantic/settings", json={"fiscal_year_start_month": 13}
            ).status_code
            == 422
        )
        assert (
            steward.put(
                "/api/v1/semantic/settings", json={"fiscal_year_start_month": 1}
            ).status_code
            == 200
        )

        # A query returns rows and its evidence.
        response = steward.post(
            "/api/v1/queries", json={"metrics": ["revenue"], "dimensions": ["status"]}
        )
        assert response.status_code == 200, response.text
        answer = response.json()
        assert [c["name"] for c in answer["columns"]] == ["status", "revenue"]
        assert len(answer["rows"]) == 3
        record = steward.get(f"/api/v1/evidence/{answer['evidence_id']}").json()
        assert record["kind"] == "query"
        assert record["sql_text"].startswith("SELECT")
        assert record["outputs"]["rows"] == answer["rows"]
        lineage = steward.get(f"/api/v1/evidence/{answer['evidence_id']}/lineage").json()
        assert {n["type"] for n in lineage["nodes"]} >= {"evidence", "dataset_version"}
        listed = steward.get("/api/v1/evidence").json()
        assert listed[0]["id"] == answer["evidence_id"]

        # Tools.
        tools = steward.get("/api/v1/tools").json()
        assert {t["name"] for t in tools} == set(TOOLS)
        kpi = steward.post("/api/v1/tools/kpi", json={"metric": "revenue"})
        assert kpi.status_code == 200, kpi.text
        today = dt.datetime.now(dt.UTC).date()  # the app's real clock
        assert (
            kpi.json()["output"]["period"]
            == last_complete_period(today, TimeGrain.MONTH).isoformat()
        )
        assert steward.post("/api/v1/tools/nope", json={}).status_code == 404
        bad = steward.post("/api/v1/tools/rank", json={"metric": "revenue"})
        assert (bad.status_code, bad.json()["code"]) == (422, "validation_failed")
        rejected = steward.post("/api/v1/queries", json={"metrics": ["profit"]})
        assert (rejected.status_code, rejected.json()["code"]) == (422, "query_rejected")

        # Other members and other organisations see nothing of it.
        assert analyst.get(f"/api/v1/evidence/{answer['evidence_id']}").status_code == 404
        assert outsider.get(f"/api/v1/evidence/{answer['evidence_id']}").status_code == 404
        assert outsider.get(f"/api/v1/evidence/{answer['evidence_id']}/lineage").status_code == 404
        assert outsider.get("/api/v1/semantic/model").json()["metrics"] == []
        assert outsider.get("/api/v1/semantic/metrics/revenue/versions").status_code == 404
        theirs = outsider.post("/api/v1/queries", json={"metrics": ["revenue"]})
        assert (theirs.status_code, theirs.json()["code"]) == (422, "query_rejected")

        # Without IE_QUERY_DATABASE_URL the endpoints say so instead of failing obscurely.
        missing = unconfigured.post("/api/v1/queries", json={"metrics": ["revenue"]})
        assert (missing.status_code, missing.json()["code"]) == (500, "configuration_error")
