"""Health endpoints used by container platforms and load balancers.

* ``/health/live``  - "is the process alive?" Never checks dependencies: if the
  database is down, restarting the API would not help, so liveness stays 200.
* ``/health/ready`` - "can this instance serve traffic?" Runs readiness checks.
  Returns 503 if any check fails, so the load balancer stops routing to it.

Phase 1 has no dependencies yet, so readiness has no checks. Phase 2 registers
a database check (connectivity + migrations at head).
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from enum import StrEnum
from typing import Literal

from fastapi import APIRouter, Request, Response
from pydantic import BaseModel

import insight_engine

ReadinessCheck = Callable[[], Awaitable[bool]]

router = APIRouter(prefix="/health", tags=["health"])


class CheckStatus(StrEnum):
    OK = "ok"
    FAILED = "failed"


class LiveResponse(BaseModel):
    status: Literal["ok"] = "ok"
    version: str


class ReadyResponse(BaseModel):
    status: CheckStatus
    checks: dict[str, CheckStatus]


@router.get("/live", response_model=LiveResponse)
async def live() -> LiveResponse:
    return LiveResponse(version=insight_engine.__version__)


@router.get(
    "/ready",
    response_model=ReadyResponse,
    responses={503: {"model": ReadyResponse, "description": "One or more checks failed"}},
)
async def ready(request: Request, response: Response) -> ReadyResponse:
    checks: dict[str, ReadinessCheck] = request.app.state.readiness_checks
    results: dict[str, CheckStatus] = {}
    for name, check in checks.items():
        try:
            passed = await check()
        except Exception:  # a crashing check means "not ready", never a 500
            passed = False
        results[name] = CheckStatus.OK if passed else CheckStatus.FAILED

    overall = (
        CheckStatus.OK if all(s is CheckStatus.OK for s in results.values()) else CheckStatus.FAILED
    )
    if overall is CheckStatus.FAILED:
        response.status_code = 503
    return ReadyResponse(status=overall, checks=results)
