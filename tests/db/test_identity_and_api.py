"""Identity resolution and the database-backed API endpoints."""

from __future__ import annotations

from collections.abc import Callable

from fastapi.testclient import TestClient
from sqlalchemy import Engine

from insight_engine.api.app import create_app
from insight_engine.core.config import load_settings
from insight_engine.domain.enums import OrgRole
from insight_engine.iam.identity import resolve_identity
from insight_engine.persistence.database import create_session_factory
from tests.db.conftest import APP_URL, MIGRATOR_URL, SeededOrg

OrgFactory = Callable[..., SeededOrg]


def _client(**overrides: object) -> TestClient:
    values: dict[str, object] = {
        "environment": "test",
        "database_url": APP_URL,
        "migration_database_url": MIGRATOR_URL,
        **overrides,
    }
    settings = load_settings(_env_file=None, **values)
    return TestClient(create_app(settings), raise_server_exceptions=False)


def test_resolve_identity_returns_membership(app_engine: Engine, make_org: OrgFactory) -> None:
    org = make_org(role=OrgRole.DATA_STEWARD)

    context = resolve_identity(
        create_session_factory(app_engine), email=org.email.upper(), org_slug=org.slug
    )

    assert context is not None
    assert (context.org_id, context.user_id, context.role) == (
        org.id,
        org.user_id,
        OrgRole.DATA_STEWARD,
    )
    assert context.email == org.email  # citext: case-insensitive match


def test_resolve_identity_rejects_wrong_org_unknown_user_and_disabled_user(
    app_engine: Engine, make_org: OrgFactory
) -> None:
    org_a, org_b = make_org(), make_org()
    disabled = make_org(user_status="disabled")
    factory = create_session_factory(app_engine)

    assert resolve_identity(factory, email=org_a.email, org_slug=org_b.slug) is None
    assert resolve_identity(factory, email="nobody@example.test", org_slug=org_a.slug) is None
    assert resolve_identity(factory, email=disabled.email, org_slug=disabled.slug) is None


def test_me_returns_the_development_identity(app_engine: Engine, make_org: OrgFactory) -> None:
    org = make_org(role=OrgRole.ORG_ADMIN)

    with _client(
        dev_identity_enabled=True, dev_org_slug=org.slug, dev_user_email=org.email
    ) as client:
        response = client.get("/api/v1/me")

    assert response.status_code == 200
    body = response.json()
    assert body["organization"]["id"] == str(org.id)
    assert body["organization"]["slug"] == org.slug
    assert body["user"]["id"] == str(org.user_id)
    assert body["role"] == "org_admin"


def test_me_requires_authentication_when_dev_identity_is_disabled(app_engine: Engine) -> None:
    with _client(dev_identity_enabled=False) as client:
        response = client.get("/api/v1/me")

    assert response.status_code == 401
    assert response.json()["code"] == "authentication_required"


def test_me_explains_how_to_seed_when_dev_identity_is_missing(app_engine: Engine) -> None:
    with _client(dev_identity_enabled=True, dev_org_slug="missing-org") as client:
        response = client.get("/api/v1/me")

    assert response.status_code == 401
    assert "seed-dev" in response.json()["detail"]


def test_readiness_includes_database_check(app_engine: Engine) -> None:
    with _client() as client:
        response = client.get("/health/ready")

    assert response.status_code == 200
    assert response.json()["checks"] == {"database": "ok"}


def test_readiness_fails_with_wrong_database_credentials(app_engine: Engine) -> None:
    bad_url = APP_URL.replace("ie_app_dev_password", "wrong-password")
    with _client(database_url=bad_url) as client:
        response = client.get("/health/ready")
        live = client.get("/health/live")

    assert response.status_code == 503
    assert response.json()["checks"] == {"database": "failed"}
    assert live.status_code == 200  # liveness never depends on the database
