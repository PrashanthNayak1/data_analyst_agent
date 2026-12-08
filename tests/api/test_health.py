"""Health endpoints: liveness never depends on other systems; readiness does."""

from __future__ import annotations

from fastapi.testclient import TestClient

import insight_engine
from insight_engine.api.app import create_app
from insight_engine.core.config import Settings


def test_live_returns_ok_and_version(client: TestClient) -> None:
    response = client.get("/health/live")

    assert response.status_code == 200
    assert response.json() == {"status": "ok", "version": insight_engine.__version__}


def test_ready_with_no_checks_is_ok(client: TestClient) -> None:
    response = client.get("/health/ready")

    assert response.status_code == 200
    assert response.json() == {"status": "ok", "checks": {}}


async def _passing() -> bool:
    return True


async def _failing() -> bool:
    return False


async def _crashing() -> bool:
    raise ConnectionError("database unreachable")


def test_ready_returns_503_and_names_the_failing_checks(settings: Settings) -> None:
    app = create_app(
        settings,
        readiness_checks={"database": _failing, "storage": _passing, "queue": _crashing},
    )
    with TestClient(app) as client:
        response = client.get("/health/ready")

    assert response.status_code == 503
    assert response.json() == {
        "status": "failed",
        "checks": {"database": "failed", "storage": "ok", "queue": "failed"},
    }


def test_live_stays_ok_when_readiness_fails(settings: Settings) -> None:
    app = create_app(settings, readiness_checks={"database": _failing})
    with TestClient(app) as client:
        assert client.get("/health/live").status_code == 200


def test_interactive_docs_are_disabled_in_production() -> None:
    from insight_engine.core.config import load_settings

    prod = load_settings(_env_file=None, environment="production")
    with TestClient(create_app(prod)) as client:
        assert client.get("/docs").status_code == 404
        assert client.get("/openapi.json").status_code == 404


def test_cors_allows_only_configured_origins() -> None:
    from insight_engine.core.config import load_settings

    cfg = load_settings(_env_file=None, cors_origins=["http://localhost:5173"])
    with TestClient(create_app(cfg)) as client:
        allowed = client.get("/health/live", headers={"Origin": "http://localhost:5173"})
        denied = client.get("/health/live", headers={"Origin": "https://evil.example"})

    assert allowed.headers["access-control-allow-origin"] == "http://localhost:5173"
    assert "access-control-allow-origin" not in denied.headers
