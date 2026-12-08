"""Centralised translation of exceptions into RFC 9457 "problem details" responses.

Every error response has the same JSON shape and content type
``application/problem+json``::

    {"type": "about:blank", "title": "Not Found", "status": 404,
     "detail": "...", "code": "not_found", "request_id": "..."}

Clients can rely on ``code`` (stable) and ``request_id`` (to report problems).
Unexpected exceptions return a generic 500 - stack traces are logged, never sent.
"""

from __future__ import annotations

from http import HTTPStatus
from typing import Any

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from starlette.exceptions import HTTPException as StarletteHTTPException

from insight_engine.core.errors import (
    AuthenticationRequiredError,
    ConfigurationError,
    ConflictError,
    DataQualityError,
    InsightError,
    NotFoundError,
    PermissionDeniedError,
    ProviderError,
    QueryFailedError,
    QueryRejectedError,
    ValidationFailedError,
)
from insight_engine.core.logging import get_logger

PROBLEM_JSON = "application/problem+json"

STATUS_BY_ERROR: dict[type[InsightError], HTTPStatus] = {
    ValidationFailedError: HTTPStatus.UNPROCESSABLE_ENTITY,
    NotFoundError: HTTPStatus.NOT_FOUND,
    AuthenticationRequiredError: HTTPStatus.UNAUTHORIZED,
    PermissionDeniedError: HTTPStatus.FORBIDDEN,
    ConflictError: HTTPStatus.CONFLICT,
    QueryRejectedError: HTTPStatus.UNPROCESSABLE_ENTITY,
    QueryFailedError: HTTPStatus.SERVICE_UNAVAILABLE,
    DataQualityError: HTTPStatus.UNPROCESSABLE_ENTITY,
    ProviderError: HTTPStatus.BAD_GATEWAY,
    ConfigurationError: HTTPStatus.INTERNAL_SERVER_ERROR,
}

log = get_logger(__name__)


def status_for(error: InsightError) -> HTTPStatus:
    """Find the status for the most specific matching error class (walks the MRO)."""
    for cls in type(error).__mro__:
        if cls in STATUS_BY_ERROR:
            return STATUS_BY_ERROR[cls]
    return HTTPStatus.INTERNAL_SERVER_ERROR


def problem_response(
    request: Request,
    status: HTTPStatus,
    code: str,
    detail: str,
    extra: dict[str, Any] | None = None,
) -> JSONResponse:
    body: dict[str, Any] = {
        "type": "about:blank",
        "title": status.phrase,
        "status": status.value,
        "detail": detail,
        "code": code,
        "request_id": getattr(request.state, "request_id", None),
    }
    if extra:
        body.update(extra)
    return JSONResponse(status_code=status.value, content=body, media_type=PROBLEM_JSON)


async def _insight_error_handler(request: Request, exc: Exception) -> JSONResponse:
    assert isinstance(exc, InsightError)  # noqa: S101 - guaranteed by registration
    status = status_for(exc)
    log.warning(
        "request_failed", error_code=exc.code, status=status.value, internal_detail=exc.detail
    )
    return problem_response(request, status, exc.code, exc.public_message)


async def _validation_error_handler(request: Request, exc: Exception) -> JSONResponse:
    assert isinstance(exc, RequestValidationError)  # noqa: S101
    # Only location, message and type - never echo the submitted input values back.
    errors = [
        {"loc": list(err.get("loc", ())), "msg": err.get("msg"), "type": err.get("type")}
        for err in exc.errors()
    ]
    return problem_response(
        request,
        HTTPStatus.UNPROCESSABLE_ENTITY,
        "request_validation_failed",
        "The request body or parameters are invalid.",
        {"errors": errors},
    )


async def _http_exception_handler(request: Request, exc: Exception) -> JSONResponse:
    assert isinstance(exc, StarletteHTTPException)  # noqa: S101
    status = HTTPStatus(exc.status_code)
    code = status.phrase.lower().replace(" ", "_")
    return problem_response(request, status, code, str(exc.detail))


def handle_unexpected_error(request: Request, exc: Exception) -> JSONResponse:
    """Log the full exception (with traceback) and return a generic 500."""
    log.error("unhandled_exception", exc_type=type(exc).__name__, exc_info=exc)
    return problem_response(
        request,
        HTTPStatus.INTERNAL_SERVER_ERROR,
        "internal_error",
        "An unexpected error occurred. Quote the request_id when reporting this problem.",
    )


def register_error_handlers(app: FastAPI) -> None:
    app.add_exception_handler(InsightError, _insight_error_handler)
    app.add_exception_handler(RequestValidationError, _validation_error_handler)
    app.add_exception_handler(StarletteHTTPException, _http_exception_handler)
    # Unexpected exceptions are handled by request_context_middleware via
    # handle_unexpected_error, so they are logged inside the request context.
