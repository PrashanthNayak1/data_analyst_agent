"""FastAPI application factory.

Why a factory (``create_app``) instead of a module-level ``app`` object:
tests can build a fresh app with their own settings and readiness checks, and
nothing happens at import time (no config read, no logging setup).
"""

from __future__ import annotations

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware

import insight_engine
from insight_engine.api.errors import register_error_handlers
from insight_engine.api.middleware import request_context_middleware
from insight_engine.api.routes import health
from insight_engine.api.routes.health import ReadinessCheck
from insight_engine.core.config import Settings, get_settings
from insight_engine.core.logging import configure_logging, get_logger


def create_app(
    settings: Settings | None = None,
    readiness_checks: dict[str, ReadinessCheck] | None = None,
) -> FastAPI:
    settings = settings or get_settings()
    configure_logging(level=settings.log_level.value, fmt=settings.log_format.value)

    app = FastAPI(
        title="Insight Engine API",
        version=insight_engine.__version__,
        # Interactive docs are useful in dev; disabled in production to reduce exposure.
        docs_url=None if settings.is_production else "/docs",
        redoc_url=None,
        openapi_url=None if settings.is_production else "/openapi.json",
    )
    app.state.settings = settings
    app.state.readiness_checks = readiness_checks or {}

    if settings.cors_origins:
        app.add_middleware(
            CORSMiddleware,
            allow_origins=settings.cors_origins,
            allow_credentials=True,
            allow_methods=["GET", "POST", "PUT", "PATCH", "DELETE"],
            allow_headers=["Authorization", "Content-Type", "X-Request-ID"],
            expose_headers=["X-Request-ID"],
        )
    app.middleware("http")(request_context_middleware)
    register_error_handlers(app)

    app.include_router(health.router)

    get_logger(__name__).info(
        "app_created", environment=settings.environment.value, version=insight_engine.__version__
    )
    return app
