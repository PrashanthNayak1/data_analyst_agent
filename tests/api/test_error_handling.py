"""Every error becomes a consistent RFC 9457 problem-details response
with a request ID, and internal details never leak to the client."""

from __future__ import annotations

from collections.abc import Iterator

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from pydantic import BaseModel

from insight_engine.api.errors import PROBLEM_JSON
from insight_engine.api.middleware import REQUEST_ID_HEADER
from insight_engine.core.errors import NotFoundError, PermissionDeniedError, ProviderError


class _Payload(BaseModel):
    rows: int


@pytest.fixture
def error_client(app: FastAPI) -> Iterator[TestClient]:
    """App with extra routes that raise errors, to exercise the handlers."""

    @app.get("/_test/not-found")
    async def not_found() -> None:
        raise NotFoundError("Dataset not found.", detail="id=42 org=acme")

    @app.get("/_test/forbidden")
    async def forbidden() -> None:
        raise PermissionDeniedError()

    @app.get("/_test/provider")
    async def provider() -> None:
        raise ProviderError(detail="openai 503 upstream")

    @app.get("/_test/crash")
    async def crash() -> None:
        raise RuntimeError("secret internal state: password=hunter2")

    @app.post("/_test/validate")
    async def validate(payload: _Payload) -> _Payload:
        return payload

    with TestClient(app, raise_server_exceptions=False) as client:
        yield client


@pytest.mark.parametrize(
    ("path", "status", "code"),
    [
        ("/_test/not-found", 404, "not_found"),
        ("/_test/forbidden", 403, "permission_denied"),
        ("/_test/provider", 502, "provider_error"),
        ("/_test/crash", 500, "internal_error"),
        ("/does-not-exist", 404, "not_found"),
    ],
)
def test_errors_map_to_problem_details(
    error_client: TestClient, path: str, status: int, code: str
) -> None:
    response = error_client.get(path)

    assert response.status_code == status
    assert response.headers["content-type"] == PROBLEM_JSON
    body = response.json()
    assert body["status"] == status
    assert body["code"] == code
    assert body["type"] == "about:blank"
    assert body["title"]
    assert body["request_id"] == response.headers[REQUEST_ID_HEADER]


def test_internal_detail_is_not_returned(error_client: TestClient) -> None:
    body = error_client.get("/_test/not-found").json()

    assert body["detail"] == "Dataset not found."
    assert "acme" not in str(body)


def test_unexpected_exception_returns_generic_message_without_internals(
    error_client: TestClient,
) -> None:
    response = error_client.get("/_test/crash")

    assert response.status_code == 500
    assert "hunter2" not in response.text
    assert "RuntimeError" not in response.text
    assert "Traceback" not in response.text


def test_request_validation_errors_do_not_echo_input(error_client: TestClient) -> None:
    response = error_client.post("/_test/validate", json={"rows": "<script>alert(1)</script>"})

    assert response.status_code == 422
    body = response.json()
    assert body["code"] == "request_validation_failed"
    assert body["errors"][0]["loc"] == ["body", "rows"]
    assert "<script>" not in response.text


def test_valid_incoming_request_id_is_reused(error_client: TestClient) -> None:
    response = error_client.get("/health/live", headers={REQUEST_ID_HEADER: "lb-trace-0001"})

    assert response.headers[REQUEST_ID_HEADER] == "lb-trace-0001"


@pytest.mark.parametrize("bad_id", ["short", "has spaces in it", "x" * 65, "inject\nnewline-id"])
def test_invalid_incoming_request_id_is_replaced(error_client: TestClient, bad_id: str) -> None:
    response = error_client.get("/health/live", headers={REQUEST_ID_HEADER: bad_id})

    returned = response.headers[REQUEST_ID_HEADER]
    assert returned != bad_id
    assert len(returned) == 32  # uuid4 hex
