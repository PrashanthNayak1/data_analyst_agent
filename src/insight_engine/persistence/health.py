"""Database readiness: reachable, and schema migrated to the latest revision.

An instance whose code expects revision N but whose database is at N-1 must
not receive traffic: its queries would fail on missing columns. Checking the
Alembic revision catches a forgotten ``alembic upgrade head`` before users do.
"""

from __future__ import annotations

from functools import lru_cache
from pathlib import Path

from alembic.script import ScriptDirectory
from sqlalchemy import Engine, text
from sqlalchemy.exc import SQLAlchemyError

from insight_engine.core.logging import get_logger

MIGRATIONS_DIR = Path(__file__).parent / "migrations"

log = get_logger(__name__)


@lru_cache(maxsize=1)
def expected_revision() -> str | None:
    """The head revision shipped with this code."""
    return ScriptDirectory(str(MIGRATIONS_DIR)).get_current_head()


def database_ready(engine: Engine) -> bool:
    try:
        with engine.connect() as conn:
            current = conn.execute(text("SELECT version_num FROM public.alembic_version")).scalar()
    except SQLAlchemyError as exc:
        log.warning("database_not_ready", reason=type(exc).__name__)
        return False
    expected = expected_revision()
    if current != expected:
        log.warning("database_schema_outdated", current=current, expected=expected)
        return False
    return True
