"""Engine and session creation.

* One ``Engine`` (connection pool) per process, created from settings.
* Every connection gets a server-side ``statement_timeout`` so a runaway query
  is cancelled by PostgreSQL itself, regardless of what the application does.
* ``pool_pre_ping`` replaces dead connections (e.g. after a database restart)
  transparently instead of failing the next request.
"""

from __future__ import annotations

from sqlalchemy import Engine, create_engine, make_url
from sqlalchemy.orm import Session, sessionmaker

from insight_engine.core.config import Settings
from insight_engine.core.errors import ConfigurationError


def create_db_engine(url: str, *, statement_timeout_ms: int, pool_size: int = 5) -> Engine:
    return create_engine(
        url,
        pool_size=pool_size,
        max_overflow=pool_size,
        pool_pre_ping=True,
        pool_recycle=1800,
        connect_args={
            "options": f"-c statement_timeout={statement_timeout_ms}",
            "application_name": "insight_engine",
            "connect_timeout": 5,
        },
    )


def create_app_engine(settings: Settings) -> Engine:
    """Engine for the running application (least-privileged ``ie_app`` role)."""
    if settings.database_url is None:
        raise ConfigurationError("IE_DATABASE_URL is not configured.")
    return create_db_engine(
        settings.database_url.get_secret_value(),
        statement_timeout_ms=settings.db_statement_timeout_ms,
        pool_size=settings.db_pool_size,
    )


def libpq_url(url: str) -> str:
    """SQLAlchemy URL (``postgresql+psycopg://...``) -> plain libpq URL for psycopg.connect."""
    return make_url(url).set(drivername="postgresql").render_as_string(hide_password=False)


def create_session_factory(engine: Engine) -> sessionmaker[Session]:
    # expire_on_commit=False: objects stay readable after commit (we return them
    # to callers after the transaction ends).
    return sessionmaker(bind=engine, expire_on_commit=False, autoflush=False)
