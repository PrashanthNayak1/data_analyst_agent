"""Request-ID (correlation ID) middleware and access logging.

Every request gets an ID. If the caller (e.g. a load balancer) sends a valid
``X-Request-ID`` header, we reuse it so the request can be traced across
systems; otherwise we generate one. The ID is:

* stored on ``request.state.request_id`` (used in error responses),
* bound into structlog context variables (appears on every log line),
* returned in the ``X-Request-ID`` response header - including on 500 errors.
"""

from __future__ import annotations

import re
import time
import uuid
from collections.abc import Awaitable, Callable

import structlog
from fastapi import Request, Response

from insight_engine.api.errors import handle_unexpected_error
from insight_engine.core.logging import get_logger

REQUEST_ID_HEADER = "X-Request-ID"
# Accept only short, safe IDs from callers - prevents log injection via headers.
_VALID_REQUEST_ID = re.compile(r"^[A-Za-z0-9._-]{8,64}$")

log = get_logger("insight_engine.access")


def resolve_request_id(incoming: str | None) -> str:
    if incoming and _VALID_REQUEST_ID.fullmatch(incoming):
        return incoming
    return uuid.uuid4().hex


async def request_context_middleware(
    request: Request, call_next: Callable[[Request], Awaitable[Response]]
) -> Response:
    request_id = resolve_request_id(request.headers.get(REQUEST_ID_HEADER))
    request.state.request_id = request_id

    structlog.contextvars.clear_contextvars()
    structlog.contextvars.bind_contextvars(request_id=request_id)
    started = time.perf_counter()

    try:
        response = await call_next(request)
    except Exception as exc:
        # Unexpected errors still get a problem-details body and the request ID.
        response = handle_unexpected_error(request, exc)

    log.info(
        "request_finished",
        method=request.method,
        path=request.url.path,
        status=response.status_code,
        duration_ms=round((time.perf_counter() - started) * 1000, 2),
    )
    structlog.contextvars.clear_contextvars()

    response.headers[REQUEST_ID_HEADER] = request_id
    return response
