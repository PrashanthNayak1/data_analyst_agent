"""Phase 3a against real PostgreSQL: dataset permissions, catalog search, PII
detection and masking, the referential rule, lineage and source health.

Exit criteria checked here (docs/planning/phase-03-proposal.md section 4):

- users without a grant get 404 and the dataset is absent from the catalog;
- PII is masked for roles without permission, and detection finds the planted
  PII columns of the synthetic customers file (and none of its decoys).
"""

from __future__ import annotations

import io
import uuid
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import Engine, text
from sqlalchemy.orm import Session, sessionmaker

from insight_engine.api.app import create_app
from insight_engine.catalog import pii
from insight_engine.catalog import service as catalog
from insight_engine.core.config import load_settings
from insight_engine.core.errors import (
    ConflictError,
    NotFoundError,
    PermissionDeniedError,
    ValidationFailedError,
)
from insight_engine.core.ids import uuid7
from insight_engine.domain.enums import DatasetPermissionLevel, OrgRole, QualitySeverity
from insight_engine.iam.context import SecurityContext
from insight_engine.ingestion.pipeline import INGEST_JOB_TYPE, IngestionPipeline, IngestLimits
from insight_engine.ingestion.service import get_dataset, list_datasets, request_upload
from insight_engine.ingestion.storage import LocalFileStorage
from insight_engine.jobs.worker import Worker
from insight_engine.persistence.database import create_session_factory
from insight_engine.quality import service as quality
from insight_engine.quality.service import ASSESS_JOB_TYPE, QualityAssessor
from insight_engine.synthetic.customers import generate_customers
from insight_engine.synthetic.retail import HEADER as ORDER_HEADER
from insight_engine.synthetic.retail import MISSING_TOKENS, generate_retail_orders
from tests.db.conftest import APP_URL, INGEST_URL, MIGRATOR_URL, SeededOrg

OrgFactory = Callable[..., SeededOrg]
READER, EDITOR, OWNER = (
    DatasetPermissionLevel.READER,
    DatasetPermissionLevel.EDITOR,
    DatasetPermissionLevel.OWNER,
)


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
        worker_id="catalog-test",
    )
    return Env(factory, storage, worker)


@dataclass(frozen=True)
class Team:
    """One organisation with a member in every role (plus a second steward)."""

    admin: SecurityContext
    steward: SecurityContext
    steward2: SecurityContext
    analyst: SecurityContext
    viewer: SecurityContext
    org: SeededOrg


@pytest.fixture
def team(make_org: OrgFactory, migrator_engine: Engine) -> Iterator[Team]:
    org = make_org(role=OrgRole.ORG_ADMIN)
    added: list[uuid.UUID] = []

    def member(role: OrgRole, label: str) -> SecurityContext:
        user_id = uuid7()
        email = f"{label}-{org.slug}@example.test"
        with migrator_engine.begin() as conn:
            conn.execute(
                text("INSERT INTO app.users (id, email, display_name) VALUES (:id, :e, :n)"),
                {"id": user_id, "e": email, "n": label.title()},
            )
            conn.execute(
                text(
                    "INSERT INTO app.memberships (id, org_id, user_id, role) "
                    "VALUES (:id, :org, :user, :role)"
                ),
                {"id": uuid7(), "org": org.id, "user": user_id, "role": role.value},
            )
        added.append(user_id)
        return SecurityContext(org.id, org.slug, "org", user_id, email, role)

    admin = SecurityContext(org.id, org.slug, "org", org.user_id, org.email, OrgRole.ORG_ADMIN)
    yield Team(
        admin=admin,
        steward=member(OrgRole.DATA_STEWARD, "steward"),
        steward2=member(OrgRole.DATA_STEWARD, "steward2"),
        analyst=member(OrgRole.ANALYST, "analyst"),
        viewer=member(OrgRole.VIEWER, "viewer"),
        org=org,
    )
    with migrator_engine.begin() as conn:  # the organisation itself is removed by make_org
        conn.execute(text("DELETE FROM app.memberships WHERE user_id = ANY(:ids)"), {"ids": added})
        conn.execute(text("DELETE FROM app.users WHERE id = ANY(:ids)"), {"ids": added})


def upload(env: Env, context: SecurityContext, content: bytes, name: str) -> uuid.UUID:
    outcome = request_upload(
        env.factory,
        env.storage,
        context,
        filename=f"{name}.csv",
        stream=io.BytesIO(content),
        dataset_name=name,
        sheet=None,
        max_bytes=50_000_000,
    )
    env.worker.run_until_empty()
    return outcome.dataset_id


def visible_names(env: Env, context: SecurityContext) -> set[str]:
    return {d.name for d in list_datasets(env.factory, context)}


# ----------------------------------------------------------------------------- permissions


def test_dataset_permissions(env: Env, team: Team) -> None:
    dataset_id = upload(env, team.steward, b"id,amount\n1,5\n2,7\n", "Payroll")
    upload(env, team.steward, b"id\n1\n", "Public stuff")

    # No grants yet: the Phase 2 behaviour - everyone sees it, stewards edit it.
    for member in (team.admin, team.steward, team.steward2, team.analyst, team.viewer):
        assert "Payroll" in visible_names(env, member)
    quality.request_assessment(env.factory, team.steward2, dataset_id)
    env.worker.run_until_empty()

    # The first grant restricts the dataset, and its author becomes owner automatically.
    grants = catalog.set_grant(env.factory, team.steward, dataset_id, team.analyst.user_id, READER)
    assert {(g.user_id, g.level) for g in grants} == {
        (team.analyst.user_id, "reader"),
        (team.steward.user_id, "owner"),
    }

    # Without a grant: invisible everywhere and every read is a 404, never a 403.
    assert visible_names(env, team.steward2) == {"Public stuff"}
    assert visible_names(env, team.viewer) == {"Public stuff"}
    names = {e.name for e in catalog.search_catalog(env.factory, team.steward2, query="pay")}
    assert names == set()
    for read in (
        lambda: get_dataset(env.factory, team.steward2, dataset_id),
        lambda: quality.get_profile(env.factory, team.steward2, dataset_id),
        lambda: quality.get_latest_report(env.factory, team.steward2, dataset_id),
        lambda: quality.list_rules(env.factory, team.steward2, dataset_id),
        lambda: catalog.dataset_lineage(env.factory, team.steward2, dataset_id),
        lambda: quality.request_assessment(env.factory, team.steward2, dataset_id),
        lambda: catalog.list_grants(env.factory, team.steward2, dataset_id),
    ):
        with pytest.raises(NotFoundError):
            read()
    # Uploading a new version of it by name is refused the same way.
    with pytest.raises(NotFoundError):
        upload(env, team.steward2, b"id,amount\n9,9\n", "Payroll")

    # A reader may read but not change; the admin sees everything.
    assert get_dataset(env.factory, team.analyst, dataset_id).dataset.name == "Payroll"
    assert "Payroll" in visible_names(env, team.admin)
    with pytest.raises(PermissionDeniedError):
        catalog.update_dataset(env.factory, team.analyst, dataset_id, {"description": "x"})

    # Editor: a steward with an editor grant can edit but not manage access.
    catalog.set_grant(env.factory, team.steward, dataset_id, team.steward2.user_id, EDITOR)
    catalog.update_dataset(env.factory, team.steward2, dataset_id, {"description": "Salaries"})
    with pytest.raises(PermissionDeniedError):
        catalog.set_grant(env.factory, team.steward2, dataset_id, team.viewer.user_id, READER)

    # The last owner cannot leave while others still hold grants.
    with pytest.raises(ConflictError):
        catalog.revoke_grant(env.factory, team.steward, dataset_id, team.steward.user_id)
    with pytest.raises(ConflictError):
        catalog.set_grant(env.factory, team.steward, dataset_id, team.steward.user_id, READER)
    with pytest.raises(ValidationFailedError):  # not a member of this organisation
        catalog.set_grant(env.factory, team.admin, dataset_id, uuid7(), READER)
    with pytest.raises(NotFoundError):
        catalog.revoke_grant(env.factory, team.steward, dataset_id, team.viewer.user_id)

    # Removing every grant makes the dataset org-wide again.
    for user in (team.analyst, team.steward2, team.steward):
        remaining = catalog.revoke_grant(env.factory, team.admin, dataset_id, user.user_id)
    assert remaining == []
    assert "Payroll" in visible_names(env, team.viewer)


def test_a_steward_cannot_lock_themselves_out(env: Env, team: Team) -> None:
    dataset_id = upload(env, team.steward, b"id\n1\n", "Mine")
    with pytest.raises(ConflictError, match="lock you out"):
        catalog.set_grant(env.factory, team.steward, dataset_id, team.steward.user_id, READER)
    grants = catalog.set_grant(env.factory, team.steward, dataset_id, team.steward.user_id, OWNER)
    assert [(g.user_id, g.level) for g in grants] == [(team.steward.user_id, "owner")]
    # Admins never need a grant, so restricting does not add one for them.
    other = upload(env, team.admin, b"id\n1\n", "Theirs")
    grants = catalog.set_grant(env.factory, team.admin, other, team.analyst.user_id, READER)
    assert [g.user_id for g in grants] == [team.analyst.user_id]


# ----------------------------------------------------------------------------- search


def test_catalog_search(env: Env, team: Team) -> None:
    orders = upload(env, team.steward, b"order_id,customer_ref,amount\n1,C1,5\n", "Customer Orders")
    inventory = upload(env, team.steward, b"sku,warehouse,on_hand\nA,W1,3\n", "Inventory")
    upload(env, team.steward, b"x\n1\n", "Misc")
    catalog.update_dataset(
        env.factory,
        team.steward,
        inventory,
        {"description": "Stock levels shipped from each warehouse", "tags": ["Supply", "daily"]},
    )
    quality.certify_dataset(env.factory, team.steward, orders)

    def names(**kwargs: object) -> list[str]:
        return [e.name for e in catalog.search_catalog(env.factory, team.analyst, **kwargs)]  # type: ignore[arg-type]

    assert names() == ["Customer Orders", "Inventory", "Misc"]  # no query: everything visible
    assert names(query="Customer Orders") == ["Customer Orders"]
    assert names(query="custmer") == ["Customer Orders"]  # trigram similarity: typo tolerated
    assert names(query="customer_ref") == ["Customer Orders"]  # column name
    assert names(query="supply") == ["Inventory"]  # tag
    assert names(query="ships") == ["Inventory"]  # full-text: "ships" ~ "shipped"
    assert names(tag="DAILY") == ["Inventory"]
    assert names(certified=True) == ["Customer Orders"]
    assert names(query="100%_off") == []  # wildcards are literal
    assert names(limit=1, offset=1) == ["Inventory"]

    hit = catalog.search_catalog(env.factory, team.analyst, query="customer")[0]
    assert hit.matched_on[0] == "name"
    assert hit.quality_score is not None
    assert hit.quality_passed is True
    assert (hit.current_version_no, hit.row_count) == (1, 1)
    assert hit.last_loaded_at is not None
    assert hit.owner_name == "Steward"  # the uploader owns a new dataset
    assert hit.source_name == "File uploads"

    with pytest.raises(ValidationFailedError):
        catalog.search_catalog(env.factory, team.analyst, query="x" * 201)
    with pytest.raises(ValidationFailedError):
        catalog.search_catalog(env.factory, team.analyst, limit=0)


def test_dataset_metadata_updates(env: Env, team: Team) -> None:
    dataset_id = upload(env, team.steward, b"id\n1\n", "Meta")
    updated = catalog.update_dataset(
        env.factory,
        team.steward,
        dataset_id,
        {
            "tags": ["A", "a", "b"],
            "owner_user_id": team.analyst.user_id,
            "classification": "sensitive",
        },
    )
    assert (updated.tags, updated.owner_user_id, updated.classification) == (
        ["a", "b"],
        team.analyst.user_id,
        "sensitive",
    )
    cleared = catalog.update_dataset(env.factory, team.steward, dataset_id, {"description": "  "})
    assert cleared.description is None
    assert cleared.tags == ["a", "b"]
    with pytest.raises(ValidationFailedError, match="Unknown fields"):
        catalog.update_dataset(env.factory, team.steward, dataset_id, {"name": "x"})
    with pytest.raises(ValidationFailedError, match="not a member"):
        catalog.update_dataset(env.factory, team.steward, dataset_id, {"owner_user_id": uuid7()})
    with pytest.raises(PermissionDeniedError):
        catalog.update_dataset(env.factory, team.analyst, dataset_id, {"tags": []})


# ----------------------------------------------------------------------------- PII


@pytest.fixture(scope="module")
def customers_csv() -> tuple[bytes, dict[str, str]]:
    result = generate_customers(1000, seed=5, missing_customers=3)
    return result.data.csv_bytes(), result.pii_columns


def test_pii_detection_and_masking(
    env: Env, team: Team, customers_csv: tuple[bytes, dict[str, str]]
) -> None:
    content, planted = customers_csv
    dataset_id = upload(env, team.steward, content, "Customers")

    _, steward_view = quality.get_profile(env.factory, team.steward, dataset_id)
    suggested = {
        c.name: c.pii_suggestion["kinds"][0] for c in steward_view if c.pii_suggestion is not None
    }
    assert suggested == planted  # every planted column, and none of the decoys
    report, _ = quality.get_latest_report(env.factory, team.steward, dataset_id)
    assert report.summary["pii_suggested_columns"] == sorted(planted)

    by_name = {c.name: c for c in steward_view}
    assert not by_name["contact"].masked  # stewards approve sensitive data: they see it
    assert "@" in by_name["contact"].profile["top_values"][0]["value"]  # type: ignore[index]

    _, analyst_view = quality.get_profile(env.factory, team.analyst, dataset_id)
    masked = {c.name for c in analyst_view if c.masked}
    assert masked == set(planted)
    contact = next(c for c in analyst_view if c.name == "contact")
    assert contact.profile is not None
    assert {tv["value"] for tv in contact.profile["top_values"]} == {pii.MASK}
    assert contact.profile["min_value"] is None  # text columns have no min/max to hide
    dob = next(c for c in analyst_view if c.name == "date_of_birth")
    assert dob.profile is not None
    assert dob.profile["max_value"] == pii.MASK
    assert dob.profile["histogram"] is None  # bucket bounds would reveal min and max
    assert dob.classification.value == "pii"
    assert not dob.classification_reviewed

    # A steward's decision overrides the suggestion and carries over to new versions.
    catalog.annotate_column(
        env.factory,
        team.steward,
        dataset_id,
        "date_of_birth",
        {"classification": "internal", "description": "Birth date", "semantic_type": None},
    )
    catalog.annotate_column(
        env.factory, team.steward, dataset_id, "segment", {"semantic_type": "category"}
    )
    upload(env, team.steward, content.replace(b"Enterprise", b"Large"), "Customers")
    _, analyst_view = quality.get_profile(env.factory, team.analyst, dataset_id)
    dob = next(c for c in analyst_view if c.name == "date_of_birth")
    assert (dob.masked, dob.classification_reviewed, dob.description) == (
        False,
        True,
        "Birth date",
    )
    assert next(c for c in analyst_view if c.name == "segment").semantic_type == "category"

    # Clearing the decision brings the suggestion (and the mask) back.
    catalog.annotate_column(
        env.factory, team.steward, dataset_id, "date_of_birth", {"classification": None}
    )
    _, analyst_view = quality.get_profile(env.factory, team.analyst, dataset_id)
    assert next(c for c in analyst_view if c.name == "date_of_birth").masked

    with pytest.raises(NotFoundError):
        catalog.annotate_column(env.factory, team.steward, dataset_id, "nope", {"description": "x"})
    with pytest.raises(ValidationFailedError, match="semantic type"):
        catalog.annotate_column(
            env.factory, team.steward, dataset_id, "segment", {"semantic_type": "banana"}
        )
    with pytest.raises(PermissionDeniedError):
        catalog.annotate_column(
            env.factory, team.analyst, dataset_id, "contact", {"classification": "public"}
        )


def test_issue_samples_of_pii_columns_are_masked(env: Env, team: Team) -> None:
    content = b"email,amount\na@example.com,1\nnot-an-email,2\nb@example.com,3\n"
    dataset_id = upload(env, team.steward, content, "Contacts")
    quality.create_rule(
        env.factory,
        team.steward,
        dataset_id,
        name="valid email",
        rule_type="regex",
        config={"column": "email", "pattern": "^[^@]+@[^@]+$"},
        severity=QualitySeverity.WARNING,
    )
    quality.request_assessment(env.factory, team.steward, dataset_id)
    env.worker.run_until_empty()

    def sample(context: SecurityContext) -> object:
        _, issues = quality.get_latest_report(env.factory, context, dataset_id)
        issue = next(i for i in issues if i.check_type == "rule:regex")
        return issue.samples[0]["value"]

    assert sample(team.steward) == "not-an-email"
    assert sample(team.analyst) == pii.MASK


# ----------------------------------------------------------------------------- referential


def test_referential_rule(env: Env, team: Team) -> None:
    orders_data = generate_retail_orders(1000, seed=5, missing_rate=0.02)
    customers = generate_customers(1000, seed=5, missing_customers=3)
    index = ORDER_HEADER.index("customer_id")
    orphans = sum(
        1 for row in orders_data.rows if row[index] in set(customers.missing_customer_ids)
    )
    assert orphans > 0  # the planted problem really is in the data
    orders = upload(env, team.steward, orders_data.csv_bytes(), "Orders")
    people = upload(env, team.steward, customers.data.csv_bytes(), "Customers")

    def create(config: dict[str, object], context: SecurityContext = team.steward) -> object:
        return quality.create_rule(
            env.factory,
            context,
            orders,
            name=f"ref-{uuid.uuid4().hex[:6]}",
            rule_type="referential",
            config=config,
            severity=QualitySeverity.BLOCKING,
        )

    rule = create(
        {"column": "customer_id", "ref_dataset_id": str(people), "ref_column": "customer_id"}
    )
    assert rule.config["ref_dataset_id"] == str(people)  # type: ignore[attr-defined]
    quality.request_assessment(env.factory, team.steward, orders)
    env.worker.run_until_empty()
    report, issues = quality.get_latest_report(env.factory, team.steward, orders)
    issue = next(i for i in issues if i.check_type == "rule:referential")
    assert issue.violation_count == orphans
    assert {s["value"] for s in issue.samples} <= set(customers.missing_customer_ids)
    assert "Customers".lower() in issue.message.lower()
    assert not report.passed
    # Missing customer ids are not violations: that is the not_null rule's job.
    assert all(s["value"] not in MISSING_TOKENS for s in issue.samples)

    with pytest.raises(ValidationFailedError, match="another dataset"):
        create({"column": "customer_id", "ref_dataset_id": str(orders), "ref_column": "order_id"})
    with pytest.raises(ValidationFailedError, match="Unknown column"):
        create({"column": "customer_id", "ref_dataset_id": str(people), "ref_column": "nope"})
    with pytest.raises(ValidationFailedError, match="cannot be compared"):
        create({"column": "quantity", "ref_dataset_id": str(people), "ref_column": "customer_id"})
    with pytest.raises(NotFoundError):
        create({"column": "customer_id", "ref_dataset_id": str(uuid7()), "ref_column": "x"})

    # If the referenced dataset becomes unavailable, the rule reports an error, not a crash.
    with env.factory() as s, s.begin():
        s.execute(
            text("SELECT set_config('app.current_org_id', :o, true)"), {"o": str(team.org.id)}
        )
        s.execute(text("DELETE FROM app.quality_rules WHERE dataset_id = :d"), {"d": people})
        s.execute(
            text("UPDATE app.datasets SET current_version_id = NULL WHERE id = :d"), {"d": people}
        )
    quality.request_assessment(env.factory, team.steward, orders)
    env.worker.run_until_empty()
    _, issues = quality.get_latest_report(env.factory, team.steward, orders)
    assert any(i.check_type == "rule_error" for i in issues)


# ----------------------------------------------------------------------------- lineage, health


def test_lineage_and_source_health(env: Env, team: Team) -> None:
    dataset_id = upload(env, team.steward, b"id\n1\n2\n", "Tracked")
    graph = catalog.dataset_lineage(env.factory, team.analyst, dataset_id)
    relations = sorted((e.from_type, e.relation, e.to_type) for e in graph.edges)
    assert relations == [
        ("data_source", "loaded_into", "dataset_version"),
        ("dataset_version", "assessed_by", "quality_report"),
    ]
    labels = sorted(n.label.split(" (")[0] for n in graph.nodes)
    assert labels == ["File uploads", "quality report", "version 1"]

    [(source, count)] = catalog.list_data_sources(env.factory, team.analyst)
    assert (source.health_status, source.failure_count, count) == ("healthy", 0, 1)
    assert source.last_success_at is not None

    upload(env, team.steward, b"id\n", "Tracked")  # header only: the load fails
    [(source, _)] = catalog.list_data_sources(env.factory, team.analyst)
    assert (source.health_status, source.failure_count) == ("failing", 1)
    assert source.last_error == "The file contains a header but no valid data rows."
    assert source.last_failure_at is not None

    upload(env, team.steward, b"id\n1\n2\n3\n", "Tracked")
    [(source, _)] = catalog.list_data_sources(env.factory, team.analyst)
    assert (source.health_status, source.failure_count) == ("healthy", 0)
    graph = catalog.dataset_lineage(env.factory, team.analyst, dataset_id)
    assert {n.label.split(" (")[0] for n in graph.nodes} >= {"version 1", "version 2", "version 3"}

    # Restricting the only dataset hides it from the analyst's source count too.
    catalog.set_grant(env.factory, team.steward, dataset_id, team.steward2.user_id, READER)
    [(_, count)] = catalog.list_data_sources(env.factory, team.analyst)
    assert count == 0


# ----------------------------------------------------------------------------- API


def test_catalog_api(env: Env, team: Team, tmp_path: Path, migrator_engine: Engine) -> None:
    dataset_id = upload(env, team.admin, b"id,email\n1,a@example.com\n2,b@example.com\n", "Api Set")

    def client_for(email: str) -> TestClient:
        settings = load_settings(
            _env_file=None,
            environment="test",
            database_url=APP_URL,
            migration_database_url=MIGRATOR_URL,
            dev_identity_enabled=True,
            dev_org_slug=team.org.slug,
            dev_user_email=email,
            storage_dir=str(tmp_path / "storage"),
        )
        return TestClient(create_app(settings), raise_server_exceptions=False)

    base = f"/api/v1/datasets/{dataset_id}"
    with client_for(team.admin.email) as admin, client_for(team.analyst.email) as analyst:
        found = admin.get("/api/v1/catalog/search", params={"q": "api"}).json()
        assert [f["name"] for f in found] == ["Api Set"]

        patched = admin.patch(base, json={"description": "Test set", "tags": ["T"]})
        assert patched.status_code == 200, patched.text
        assert (patched.json()["description"], patched.json()["tags"]) == ("Test set", ["t"])
        column = admin.patch(f"{base}/columns/email", json={"classification": "pii"})
        assert column.json()["classification"] == "pii"
        assert admin.patch(f"{base}/columns/nope", json={}).status_code == 404
        bad = admin.patch(f"{base}/columns/email", json={"classification": "secret"})
        assert bad.status_code == 422

        profile = analyst.get(f"{base}/profile").json()
        email = next(c for c in profile["columns"] if c["name"] == "email")
        assert (email["masked"], email["classification_reviewed"]) == (True, True)
        assert analyst.patch(base, json={"description": "x"}).status_code == 403

        assert admin.get(f"{base}/permissions").json() == {"restricted": False, "grants": []}
        restricted = admin.put(
            f"{base}/permissions/{team.steward.user_id}", json={"level": "owner"}
        ).json()
        assert restricted["restricted"] is True
        assert restricted["grants"][0]["email"] == team.steward.email

        # The analyst now gets 404 everywhere - including the job that loaded it.
        jobs = [
            r[0]
            for r in migrator_engine.connect().execute(
                text("SELECT id FROM app.jobs WHERE payload->>'dataset_id' = :d"),
                {"d": str(dataset_id)},
            )
        ]
        for path in (base, f"{base}/profile", f"{base}/lineage", f"/api/v1/jobs/{jobs[0]}"):
            assert analyst.get(path).status_code == 404, path
        assert analyst.get("/api/v1/catalog/search").json() == []
        assert analyst.get(f"{base}/permissions").status_code == 404

        lineage = admin.get(f"{base}/lineage").json()
        assert {e["relation"] for e in lineage["edges"]} == {"loaded_into", "assessed_by"}
        sources = admin.get("/api/v1/data-sources").json()
        assert sources[0]["health_status"] == "healthy"

        revoked = admin.delete(f"{base}/permissions/{team.steward.user_id}").json()
        assert revoked == {"restricted": False, "grants": []}
        assert analyst.get(base).status_code == 200

    with migrator_engine.connect() as conn:
        actions = set(
            conn.execute(
                text("SELECT action FROM app.audit_events WHERE org_id = :o"), {"o": team.org.id}
            ).scalars()
        )
    assert {
        "dataset.metadata_updated",
        "column.annotated",
        "dataset.access_granted",
        "dataset.access_revoked",
    } <= actions
