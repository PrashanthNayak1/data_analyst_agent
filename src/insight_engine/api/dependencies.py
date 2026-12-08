"""FastAPI dependencies: database sessions and the caller's security context.

Dependencies are plain ``def`` functions; FastAPI runs them in a thread pool,
so the synchronous database calls (D-19) never block the event loop.
"""

from __future__ import annotations

from typing import Annotated

from fastapi import Depends, Request
from sqlalchemy.orm import Session, sessionmaker

from insight_engine.agents.retrieval import RetrievalAgent
from insight_engine.analytics.tools import AnalysisService
from insight_engine.core.config import Settings
from insight_engine.core.errors import AuthenticationRequiredError, ConfigurationError
from insight_engine.iam.context import SecurityContext
from insight_engine.iam.identity import resolve_identity


def get_settings_from_app(request: Request) -> Settings:
    settings: Settings = request.app.state.settings
    return settings


def get_session_factory(request: Request) -> sessionmaker[Session]:
    factory: sessionmaker[Session] | None = request.app.state.session_factory
    if factory is None:
        raise ConfigurationError(detail="IE_DATABASE_URL is not configured")
    return factory


def get_analysis_service(request: Request) -> AnalysisService:
    analysis: AnalysisService | None = request.app.state.analysis
    if analysis is None:
        raise ConfigurationError(detail="IE_QUERY_DATABASE_URL is not configured")
    return analysis


def get_retrieval_agent(request: Request) -> RetrievalAgent:
    agent: RetrievalAgent | None = request.app.state.retrieval
    if agent is None:
        raise ConfigurationError(
            detail="IE_OPENAI_API_KEY (or OPENAI_API_KEY) and IE_QUERY_DATABASE_URL are required"
        )
    return agent


def get_security_context(
    settings: Annotated[Settings, Depends(get_settings_from_app)],
    session_factory: Annotated[sessionmaker[Session], Depends(get_session_factory)],
) -> SecurityContext:
    """Identify the caller.

    Phase 2: only the development identity exists (local/test environments,
    enforced by settings validation). Phase 11 replaces this with token-based
    authentication behind the same function signature.
    """
    if not settings.dev_identity_enabled:
        raise AuthenticationRequiredError()
    context = resolve_identity(
        session_factory, email=settings.dev_user_email, org_slug=settings.dev_org_slug
    )
    if context is None:
        raise AuthenticationRequiredError(
            "Development identity not found. Run: uv run insight-engine-db seed-dev"
        )
    return context


SecurityContextDep = Annotated[SecurityContext, Depends(get_security_context)]
SessionFactoryDep = Annotated[sessionmaker[Session], Depends(get_session_factory)]
AnalysisServiceDep = Annotated[AnalysisService, Depends(get_analysis_service)]
RetrievalAgentDep = Annotated[RetrievalAgent, Depends(get_retrieval_agent)]
