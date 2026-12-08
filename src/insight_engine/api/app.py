"""FastAPI application factory.

Why a factory (``create_app``) instead of a module-level ``app`` object:
tests can build a fresh app with their own settings and readiness checks, and
nothing happens at import time (no config read, no logging setup).

Database: when ``IE_DATABASE_URL`` is set, the factory creates one connection
pool (engine) for the app's lifetime, registers a "database" readiness check,
and disposes the pool on shutdown.
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

import anyio.to_thread
from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
from sqlalchemy import Engine

import insight_engine
from insight_engine.api.errors import register_error_handlers
from insight_engine.api.middleware import request_context_middleware
from insight_engine.api.routes import catalog, datasets, health, me, quality
from insight_engine.api.routes.health import ReadinessCheck
from insight_engine.core.config import Settings, get_settings
from insight_engine.core.logging import configure_logging, get_logger
from insight_engine.ingestion.storage import LocalFileStorage
from insight_engine.persistence.database import create_app_engine, create_session_factory
from insight_engine.persistence.health import database_ready


def _database_check(engine: Engine) -> ReadinessCheck:
    async def check() -> bool:
        # Synchronous driver: run in a worker thread so the event loop stays free.
        return await anyio.to_thread.run_sync(database_ready, engine)

    return check


def create_app(
    settings: Settings | None = None,
    readiness_checks: dict[str, ReadinessCheck] | None = None,
) -> FastAPI:
    settings = settings or get_settings()
    configure_logging(level=settings.log_level.value, fmt=settings.log_format.value)

    engine = create_app_engine(settings) if settings.database_url is not None else None

    @asynccontextmanager
    async def lifespan(_app: FastAPI) -> AsyncIterator[None]:
        yield
        if engine is not None:
            engine.dispose()

    app = FastAPI(
        title="Insight Engine API",
        version=insight_engine.__version__,
        # Interactive docs are useful in dev; disabled in production to reduce exposure.
        docs_url=None if settings.is_production else "/docs",
        redoc_url=None,
        openapi_url=None if settings.is_production else "/openapi.json",
        lifespan=lifespan,
    )
    app.state.settings = settings
    app.state.engine = engine
    app.state.session_factory = create_session_factory(engine) if engine is not None else None
    app.state.storage = LocalFileStorage(settings.storage_dir)

    checks: dict[str, ReadinessCheck] = {}
    if engine is not None:
        checks["database"] = _database_check(engine)
    checks.update(readiness_checks or {})
    app.state.readiness_checks = checks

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
    app.include_router(me.router)
    app.include_router(datasets.router)
    app.include_router(quality.router)
    app.include_router(catalog.router)

    get_logger(__name__).info(
        "app_created",
        environment=settings.environment.value,
        version=insight_engine.__version__,
        database_configured=engine is not None,
    )
    return app
