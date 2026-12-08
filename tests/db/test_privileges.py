"""The application role has least privilege, enforced by PostgreSQL itself."""

from __future__ import annotations

from collections.abc import Callable

import pytest
from sqlalchemy import Engine, text
from sqlalchemy.exc import OperationalError, ProgrammingError

from insight_engine.core.ids import uuid7
from insight_engine.persistence.database import create_db_engine
from tests.db.conftest import APP_URL, SeededOrg

OrgFactory = Callable[..., SeededOrg]


@pytest.mark.parametrize(
    "statement",
    [
        "CREATE TABLE app.sneaky (id int)",
        "CREATE SCHEMA sneaky",
        "CREATE TABLE public.sneaky (id int)",
        "DROP TABLE app.datasets",
        "ALTER TABLE app.datasets ADD COLUMN x int",
        "ALTER TABLE app.datasets DISABLE ROW LEVEL SECURITY",
        "TRUNCATE app.jobs",
        "UPDATE public.alembic_version SET version_num = 'x'",
    ],
)
def test_app_role_cannot_change_schema_or_bypass_security(
    app_engine: Engine, statement: str
) -> None:
    with pytest.raises(ProgrammingError), app_engine.begin() as conn:
        conn.execute(text(statement))


def test_audit_events_are_append_only_for_the_app_role(
    app_engine: Engine, make_org: OrgFactory
) -> None:
    org = make_org()
    event_id = uuid7()
    with app_engine.begin() as conn:
        conn.execute(
            text("SELECT set_config('app.current_org_id', :org, true)"), {"org": str(org.id)}
        )
        conn.execute(
            text(
                "INSERT INTO app.audit_events (id, org_id, action) VALUES (:id, :org, 'test.event')"
            ),
            {"id": event_id, "org": org.id},
        )

    for statement in (
        "UPDATE app.audit_events SET action = 'tampered' WHERE id = :id",
        "DELETE FROM app.audit_events WHERE id = :id",
    ):
        with pytest.raises(ProgrammingError, match="permission denied"), app_engine.begin() as conn:
            conn.execute(text(statement), {"id": event_id})


def test_statement_timeout_cancels_long_queries() -> None:
    engine = create_db_engine(APP_URL, statement_timeout_ms=200, pool_size=1)
    try:
        with pytest.raises(OperationalError, match="statement timeout"), engine.connect() as conn:
            conn.execute(text("SELECT pg_sleep(2)"))
    finally:
        engine.dispose()
