"""Profiling, quality reports, rules and certification against real PostgreSQL.

The profile is checked against **pandas computing the same statistics
independently from the raw CSV** (FR-DQ-01), and planted problems from the
synthetic generator must be reported exactly (FR-DQ-02/03/06).
"""

from __future__ import annotations

import datetime as dt
import io
import uuid
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pandas as pd
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import Engine, text
from sqlalchemy.orm import Session, sessionmaker

from insight_engine.api.app import create_app
from insight_engine.core.config import load_settings
from insight_engine.core.errors import (
    ConflictError,
    NotFoundError,
    PermissionDeniedError,
    ValidationFailedError,
)
from insight_engine.domain.enums import OrgRole, QualitySeverity
from insight_engine.iam.context import SecurityContext
from insight_engine.ingestion.pipeline import INGEST_JOB_TYPE, IngestionPipeline, IngestLimits
from insight_engine.ingestion.service import get_dataset, request_upload
from insight_engine.ingestion.storage import LocalFileStorage
from insight_engine.jobs.worker import Worker
from insight_engine.persistence.database import create_session_factory
from insight_engine.quality import service
from insight_engine.quality.service import ASSESS_JOB_TYPE, QualityAssessor
from insight_engine.synthetic.retail import (
    MISSING_TOKENS,
    GeneratedData,
    generate_retail_orders,
    parse_day_first,
)
from tests.db.conftest import APP_URL, INGEST_URL, MIGRATOR_URL, SeededOrg

OrgFactory = Callable[..., SeededOrg]


@dataclass
class Env:
    factory: sessionmaker[Session]
    storage: LocalFileStorage
    worker: Worker


@pytest.fixture
def env(app_engine: Engine, tmp_path: Path) -> Env:
    factory = create_session_factory(app_engine)
    storage = LocalFileStorage(tmp_path / "storage")
    pipeline = IngestionPipeline(factory, storage, INGEST_URL, IngestLimits(100_000, 100, 0.2))
    worker = Worker(
        factory,
        {INGEST_JOB_TYPE: pipeline, ASSESS_JOB_TYPE: QualityAssessor(factory, INGEST_URL)},
        worker_id="quality-test",
    )
    return Env(factory, storage, worker)


def ctx(org: SeededOrg, role: OrgRole = OrgRole.DATA_STEWARD) -> SecurityContext:
    return SecurityContext(org.id, org.slug, "org", org.user_id, org.email, role)


def load(env: Env, context: SecurityContext, content: bytes, name: str = "Orders") -> uuid.UUID:
    outcome = request_upload(
        env.factory,
        env.storage,
        context,
        filename="orders.csv",
        stream=io.BytesIO(content),
        dataset_name=name,
        sheet=None,
        max_bytes=50_000_000,
    )
    assert env.worker.run_until_empty() == 2  # ingest_file, then assess_version
    return outcome.dataset_id


@pytest.fixture(scope="module")
def generated() -> GeneratedData:
    return generate_retail_orders(2000, seed=11, missing_rate=0.04)


# ----------------------------------------------------------------------------- pandas oracle


def oracle_frame(data: GeneratedData) -> pd.DataFrame:
    """Parse the raw CSV independently of our readers, converters and SQL."""
    frame = pd.read_csv(io.BytesIO(data.csv_bytes()), dtype=str, keep_default_na=False)
    frame = frame.replace(list(MISSING_TOKENS), None)
    for column in ("quantity", "unit_price", "discount_pct"):
        frame[column] = pd.to_numeric(frame[column])
    frame["revenue"] = pd.to_numeric(frame["revenue"].str.replace("[$,]", "", regex=True))
    frame["order_date"] = [
        parse_day_first(v) if "/" in v else dt.date.fromisoformat(v) for v in frame["order_date"]
    ]
    return frame


def profiles_by_name(env: Env, context: SecurityContext, dataset_id: uuid.UUID) -> dict[str, Any]:
    _, columns = service.get_profile(env.factory, context, dataset_id)
    # Attribute access keeps the assertions readable; the service returns plain dicts.
    return {c.name: SimpleNamespace(**c.profile) for c in columns if c.profile is not None}


def test_profiles_match_an_independent_pandas_computation(
    env: Env, make_org: OrgFactory, generated: GeneratedData
) -> None:
    org = make_org(role=OrgRole.DATA_STEWARD)
    dataset_id = load(env, ctx(org), generated.csv_bytes())
    profiles = profiles_by_name(env, ctx(org), dataset_id)
    frame = oracle_frame(generated)

    for column in frame.columns:
        profile = profiles[column]
        assert profile is not None, column
        assert profile.row_count == len(frame), column
        assert profile.null_count == int(frame[column].isna().sum()), column
        assert profile.distinct_count == int(frame[column].nunique()), column

    for column in ("quantity", "unit_price", "discount_pct", "revenue"):
        series, profile = frame[column].dropna(), profiles[column]
        assert profile.mean == pytest.approx(series.mean(), rel=1e-9), column
        assert profile.median == pytest.approx(series.median(), rel=1e-9), column
        assert profile.stddev == pytest.approx(series.std(), rel=1e-9), column  # ddof=1
        assert float(profile.min_value) == pytest.approx(series.min()), column
        assert float(profile.max_value) == pytest.approx(series.max()), column
        assert profile.details["q1"] == pytest.approx(series.quantile(0.25), rel=1e-9)
        assert profile.details["q3"] == pytest.approx(series.quantile(0.75), rel=1e-9)
        assert sum(b["count"] for b in profile.histogram) == len(series), column

    dates = frame["order_date"]
    assert profiles["order_date"].min_value == min(dates).isoformat()
    assert profiles["order_date"].max_value == max(dates).isoformat()
    assert sum(b["count"] for b in profiles["order_date"].histogram) == len(dates)

    region_counts = frame["region"].value_counts()
    top = profiles["region"].top_values[0]
    assert top["count"] == int(region_counts.max())
    assert profiles["region"].details["max_length"] == int(frame["region"].dropna().str.len().max())


def test_planted_problems_are_reported_exactly(
    env: Env, make_org: OrgFactory, generated: GeneratedData
) -> None:
    org = make_org(role=OrgRole.DATA_STEWARD)
    context = ctx(org)
    dataset_id = load(env, context, generated.csv_bytes())
    truth = generated.truth

    report, issues = service.get_latest_report(env.factory, context, dataset_id)
    summary = report.summary
    # Missing values per column (FR-DQ-02) ...
    assert summary["missing"]["by_column"] == truth.missing
    # ... and per month of order_date.
    by_period = summary["missing"]["by_period"]
    assert by_period["time_column"] == "order_date"
    reported = {p["period"]: p["missing"] for p in by_period["periods"] if p["missing"]}
    assert reported == truth.missing_by_month
    # Exact duplicates (FR-DQ-03).
    assert summary["duplicates"]["exact"]["extra_rows"] == truth.exact_duplicate_rows
    duplicate_issue = next(i for i in issues if i.check_type == "exact_duplicates")
    assert duplicate_issue.violation_count == truth.exact_duplicate_rows
    assert duplicate_issue.samples[0]["source_lines"]  # points back into the file

    # Outliers (FR-DQ-06): exactly the rows carrying planted outlier quantities.
    order_ids = [row[0] for row in generated.rows]
    planted_rows = sum(1 for o in order_ids if o in truth.outlier_order_ids)
    quantity = profiles_by_name(env, context, dataset_id)["quantity"]
    assert quantity.outliers["iqr"]["count"] == planted_rows
    assert quantity.outliers["robust_z"]["count"] == planted_rows
    sample_lines = [s["source_line"] for s in quantity.outliers["samples"]]
    assert all(generated.rows[line - 2][0] in truth.outlier_order_ids for line in sample_lines)

    # Business-key duplicates via a uniqueness rule, then a re-run.
    service.create_rule(
        env.factory,
        context,
        dataset_id,
        name="order id unique",
        rule_type="unique",
        config={"columns": ["order_id"]},
        severity=QualitySeverity.WARNING,
    )
    service.request_assessment(env.factory, context, dataset_id)
    assert env.worker.run_until_empty() == 1
    _, issues = service.get_latest_report(env.factory, context, dataset_id)
    unique_issue = next(i for i in issues if i.check_type == "rule:unique")
    assert unique_issue.violation_count == truth.order_id_duplicate_rows


def test_rules_blocking_and_certification(
    env: Env, make_org: OrgFactory, migrator_engine: Engine
) -> None:
    org = make_org(role=OrgRole.ORG_ADMIN)
    context = ctx(org, OrgRole.ORG_ADMIN)
    content = (
        b"id,amount,channel,code,day\n"
        b"1,10.5,Online,AB-1,2026-01-01\n"
        b"2,-3,Store,AB-2,2026-01-02\n"
        b"3,7,Fax,xx,2026-01-03\n"
        b"4,,Online,AB-4,2026-01-04\n"
    )
    dataset_id = load(env, context, content, name="Payments")
    report, _ = service.get_latest_report(env.factory, context, dataset_id)
    assert report.passed  # no rules yet: only informational issues

    specs: list[tuple[str, str, dict[str, Any], QualitySeverity]] = [
        ("amount present", "not_null", {"column": "amount"}, QualitySeverity.WARNING),
        ("no negatives", "range", {"column": "amount", "min": 0}, QualitySeverity.BLOCKING),
        (
            "known channel",
            "allowed_values",
            {"column": "channel", "values": ["Online", "Store"]},
            QualitySeverity.WARNING,
        ),
        (
            "code format",
            "regex",
            {"column": "code", "pattern": "^AB-[0-9]+$"},
            QualitySeverity.INFO,
        ),
        ("first week", "range", {"column": "day", "max": "2026-01-03"}, QualitySeverity.INFO),
        ("fresh", "freshness", {"column": "day", "max_age_days": 30}, QualitySeverity.WARNING),
    ]
    rule_ids = {}
    for name, rule_type, config, severity in specs:
        rule = service.create_rule(
            env.factory,
            context,
            dataset_id,
            name=name,
            rule_type=rule_type,
            config=config,
            severity=severity,
        )
        rule_ids[name] = rule.id
    with pytest.raises(ConflictError, match="already exists"):
        service.create_rule(
            env.factory,
            context,
            dataset_id,
            name="fresh",
            rule_type="not_null",
            config={"column": "id"},
            severity=QualitySeverity.INFO,
        )
    with pytest.raises(ValidationFailedError, match="Unknown column"):
        service.create_rule(
            env.factory,
            context,
            dataset_id,
            name="x",
            rule_type="not_null",
            config={"column": "nope"},
            severity=QualitySeverity.INFO,
        )

    service.request_assessment(env.factory, context, dataset_id)
    env.worker.run_until_empty()
    report, issues = service.get_latest_report(env.factory, context, dataset_id)
    found = {i.check_type + ":" + (i.column_name or ""): i for i in issues if i.rule_id}
    assert found["rule:not_null:amount"].violation_count == 1
    negative = found["rule:range:amount"]
    assert (negative.violation_count, negative.severity) == (1, "blocking")
    assert negative.samples == [{"row_id": 2, "source_line": 3, "value": "-3"}]
    assert found["rule:allowed_values:channel"].samples[0]["value"] == "Fax"
    assert found["rule:regex:code"].violation_count == 1
    assert found["rule:range:day"].violation_count == 1
    assert found["rule:freshness:day"].violation_count == 1  # 2026-01-04 is long past
    assert issues[0].severity == "blocking"  # most severe first
    assert (report.passed, report.blocking_count) == (False, 1)
    assert report.summary["rules_evaluated"] == 6

    with pytest.raises(ConflictError, match="blocking"):
        service.certify_dataset(env.factory, context, dataset_id)
    service.delete_rule(env.factory, context, dataset_id, rule_ids["no negatives"])
    service.request_assessment(env.factory, context, dataset_id)
    env.worker.run_until_empty()
    assert service.certify_dataset(env.factory, context, dataset_id).certified

    # A new version must be reviewed again; a rule on a dropped column cannot run.
    load(env, context, b"id,channel\n1,Online\n2,Store\n", name="Payments")
    assert not get_dataset(env.factory, context, dataset_id).dataset.certified
    _, issues = service.get_latest_report(env.factory, context, dataset_id)
    errors = [i for i in issues if i.check_type == "rule_error"]
    assert {i.rule_id for i in errors} >= {rule_ids["amount present"], rule_ids["fresh"]}
    assert "Unknown column" in errors[0].message


def test_profiling_edge_cases(env: Env, make_org: OrgFactory) -> None:
    org = make_org(role=OrgRole.DATA_STEWARD)
    context = ctx(org)
    rows = "\n".join(f"{i},7,,{'yes' if i % 2 else 'no'},2026-01-0{1 + i % 5}" for i in range(20))
    dataset_id = load(env, context, f"id,constant,empty,flag,when\n{rows}\n".encode())
    profiles = profiles_by_name(env, context, dataset_id)
    constant = profiles["constant"]
    assert (constant.stddev, constant.histogram) == (0.0, None)  # min == max: no histogram
    assert constant.outliers["robust_z"]["count"] is None  # MAD = 0: undefined
    empty = profiles["empty"]
    assert (empty.null_count, empty.distinct_count, empty.top_values) == (20, 0, [])
    assert {v["value"]: v["count"] for v in profiles["flag"].top_values} == {
        "true": 10,
        "false": 10,
    }
    assert profiles["when"].details["histogram_grain"] == "day"
    report, issues = service.get_latest_report(env.factory, context, dataset_id)
    assert any(i.check_type == "missing_values" and i.column_name == "empty" for i in issues)
    assert report.summary["components"]["completeness"] == pytest.approx(1 - 20 / 100)


def test_permissions_and_tenant_isolation(env: Env, make_org: OrgFactory) -> None:
    org, other = make_org(role=OrgRole.DATA_STEWARD), make_org(role=OrgRole.DATA_STEWARD)
    dataset_id = load(env, ctx(org), b"a,b\n1,2\n3,4\n")
    analyst = ctx(org, OrgRole.ANALYST)

    assert service.get_profile(env.factory, analyst, dataset_id)[1]  # analysts can read
    for call in (
        lambda: service.request_assessment(env.factory, analyst, dataset_id),
        lambda: service.certify_dataset(env.factory, analyst, dataset_id),
        lambda: service.create_rule(
            env.factory,
            analyst,
            dataset_id,
            name="r",
            rule_type="not_null",
            config={"column": "a"},
            severity=QualitySeverity.INFO,
        ),
    ):
        with pytest.raises(PermissionDeniedError):
            call()
    # Another organisation cannot even see that the dataset exists.
    for read in (
        lambda: service.get_profile(env.factory, ctx(other), dataset_id),
        lambda: service.get_latest_report(env.factory, ctx(other), dataset_id),
        lambda: service.list_rules(env.factory, ctx(other), dataset_id),
    ):
        with pytest.raises(NotFoundError):
            read()


def test_quality_api(
    env: Env, make_org: OrgFactory, tmp_path: Path, migrator_engine: Engine
) -> None:
    org = make_org(role=OrgRole.ORG_ADMIN)
    dataset_id = load(env, ctx(org, OrgRole.ORG_ADMIN), b"id,amount\n1,5\n2,-1\n")
    settings = load_settings(
        _env_file=None,
        environment="test",
        database_url=APP_URL,
        migration_database_url=MIGRATOR_URL,
        dev_identity_enabled=True,
        dev_org_slug=org.slug,
        dev_user_email=org.email,
        storage_dir=str(tmp_path / "storage"),
    )
    base = f"/api/v1/datasets/{dataset_id}"
    with TestClient(create_app(settings), raise_server_exceptions=False) as client:
        profile = client.get(f"{base}/profile").json()
        assert [c["name"] for c in profile["columns"]] == ["id", "amount"]
        assert profile["columns"][1]["profile"]["min_value"] == "-1"

        report = client.get(f"{base}/quality-report").json()
        assert report["passed"] is True

        created = client.post(
            f"{base}/quality-rules",
            json={
                "name": "positive",
                "rule_type": "range",
                "config": {"column": "amount", "min": 0},
                "severity": "blocking",
            },
        )
        assert created.status_code == 201, created.text
        bad = client.post(
            f"{base}/quality-rules",
            json={
                "name": "bad",
                "rule_type": "regex",
                "config": {"column": "amount", "pattern": "("},
            },
        )
        assert (bad.status_code, bad.json()["code"]) == (422, "validation_failed")
        assert len(client.get(f"{base}/quality-rules").json()) == 1

        rerun = client.post(f"{base}/quality-report")
        assert rerun.status_code == 202
        env.worker.run_until_empty()
        report = client.get(f"{base}/quality-report").json()
        assert (report["passed"], report["blocking_count"]) == (False, 1)
        assert report["issues"][0]["severity"] == "blocking"

        refused = client.post(f"{base}/certify")
        assert (refused.status_code, refused.json()["code"]) == (409, "conflict")
        assert client.delete(f"{base}/quality-rules/{created.json()['id']}").status_code == 204
        assert client.delete(f"{base}/quality-rules/{uuid.uuid4()}").status_code == 404
        client.post(f"{base}/quality-report")
        env.worker.run_until_empty()
        assert client.post(f"{base}/certify").json()["certified"] is True
        assert client.get("/api/v1/datasets").json()[0]["certified"] is True

    with migrator_engine.connect() as conn:
        actions = set(
            conn.execute(
                text("SELECT action FROM app.audit_events WHERE org_id = :o"), {"o": org.id}
            ).scalars()
        )
    assert {"quality_rule.created", "quality_rule.deleted", "dataset.certified"} <= actions
