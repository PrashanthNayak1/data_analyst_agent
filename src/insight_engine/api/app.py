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
from insight_engine.agents.quality import QualityNode
from insight_engine.agents.registry import default_registry
from insight_engine.agents.retrieval import RetrievalAgent
from insight_engine.analytics.tools import AnalysisService
from insight_engine.api.errors import register_error_handlers
from insight_engine.api.middleware import request_context_middleware
from insight_engine.api.routes import analysis, catalog, datasets, health, me, quality, semantic
from insight_engine.api.routes.health import ReadinessCheck
from insight_engine.core.config import Settings, get_settings
from insight_engine.core.logging import configure_logging, get_logger
from insight_engine.ingestion.storage import LocalFileStorage
from insight_engine.llm.client import LLMClient, LLMSettings
from insight_engine.llm.openai_provider import OpenAIProvider
from insight_engine.persistence.database import create_app_engine, create_session_factory
from insight_engine.persistence.health import database_ready
from insight_engine.semantic.query import QueryService
from insight_engine.sql_safety.execution import ExecutionLimits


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
    app.state.analysis = None
    if app.state.session_factory is not None and settings.query_database_url is not None:
        queries = QueryService(
            app.state.session_factory,
            settings.query_database_url.get_secret_value(),
            ExecutionLimits(settings.query_statement_timeout_ms, settings.query_max_rows),
        )
        app.state.analysis = AnalysisService(app.state.session_factory, queries)
    app.state.retrieval = None
    if app.state.analysis is not None and settings.openai_api_key is not None:
        factory = app.state.session_factory
        llm = LLMClient(
            OpenAIProvider(
                settings.openai_api_key.get_secret_value(),
                reasoning_effort=settings.llm_reasoning_effort,
            ),
            factory,
            LLMSettings(
                model=settings.llm_model,
                max_output_tokens=settings.llm_max_output_tokens,
                timeout_seconds=settings.llm_timeout_seconds,
                max_retries=settings.llm_max_retries,
            ),
        )
        app.state.retrieval = RetrievalAgent(
            factory,
            llm,
            default_registry(factory, app.state.analysis),
            QualityNode(factory),
            today=queries.today,
        )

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
    app.include_router(semantic.router)
    app.include_router(analysis.router)

    get_logger(__name__).info(
        "app_created",
        environment=settings.environment.value,
        version=insight_engine.__version__,
        database_configured=engine is not None,
        queries_configured=app.state.analysis is not None,
        llm_configured=app.state.retrieval is not None,
    )
    return app
