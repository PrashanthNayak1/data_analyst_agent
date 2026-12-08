"""Row-level security: a session sees and writes only its own organisation's rows.

These tests connect as ``ie_app`` (the real application role). Testing as a
superuser or table owner would silently bypass RLS and prove nothing.
"""

from __future__ import annotations

from collections.abc import Callable
from typing import Any, cast

import pytest
from sqlalchemy import CursorResult, Engine, select, text
from sqlalchemy.exc import ProgrammingError

from insight_engine.core.ids import uuid7
from insight_engine.persistence.database import create_db_engine, create_session_factory
from insight_engine.persistence.models import TENANT_TABLES, Dataset, Organization, User
from insight_engine.persistence.unit_of_work import UnitOfWork
from tests.db.conftest import APP_URL, SeededOrg, insert_dataset

OrgFactory = Callable[..., SeededOrg]


def test_session_sees_only_its_own_datasets_and_organization(
    app_engine: Engine, migrator_engine: Engine, make_org: OrgFactory
) -> None:
    org_a, org_b = make_org(), make_org()
    a_dataset = insert_dataset(migrator_engine, org_a, "sales")
    insert_dataset(migrator_engine, org_b, "sales")  # same name, other tenant

    with UnitOfWork(create_session_factory(app_engine), org_a.id) as uow:
        datasets = uow.session.scalars(select(Dataset)).all()
        orgs = uow.session.scalars(select(Organization)).all()
        users = uow.session.scalars(select(User)).all()

    assert [d.id for d in datasets] == [a_dataset]
    assert [o.id for o in orgs] == [org_a.id]
    assert [u.id for u in users] == [org_a.user_id]


@pytest.mark.parametrize("table", ["organizations", "users", *TENANT_TABLES])
def test_without_tenant_context_every_table_is_empty(
    app_engine: Engine, migrator_engine: Engine, make_org: OrgFactory, table: str
) -> None:
    org = make_org()
    insert_dataset(migrator_engine, org)

    with UnitOfWork(create_session_factory(app_engine), org_id=None) as uow:
        count = uow.session.execute(text(f"SELECT count(*) FROM app.{table}")).scalar_one()  # noqa: S608 - fixed table names

    assert count == 0


def test_cannot_insert_rows_for_another_organization(
    app_engine: Engine, make_org: OrgFactory
) -> None:
    org_a, org_b = make_org(), make_org()

    with (
        pytest.raises(ProgrammingError, match="row-level security"),
        UnitOfWork(create_session_factory(app_engine), org_a.id) as uow,
    ):
        uow.session.execute(
            text(
                "INSERT INTO app.data_sources (id, org_id, kind, name) "
                "VALUES (:id, :org, 'upload', 'smuggled')"
            ),
            {"id": uuid7(), "org": org_b.id},
        )


def test_cannot_update_or_delete_another_organizations_rows(
    app_engine: Engine, migrator_engine: Engine, make_org: OrgFactory
) -> None:
    org_a, org_b = make_org(), make_org()
    b_dataset = insert_dataset(migrator_engine, org_b)

    with UnitOfWork(create_session_factory(app_engine), org_a.id) as uow:
        updated = cast(
            "CursorResult[Any]",
            uow.session.execute(
                text("UPDATE app.datasets SET name = 'hijacked' WHERE id = :id"),
                {"id": b_dataset},
            ),
        ).rowcount
        deleted = cast(
            "CursorResult[Any]",
            uow.session.execute(text("DELETE FROM app.datasets WHERE id = :id"), {"id": b_dataset}),
        ).rowcount

    assert (updated, deleted) == (0, 0)
    with migrator_engine.connect() as conn:
        name = conn.execute(
            text("SELECT name FROM app.datasets WHERE id = :id"), {"id": b_dataset}
        ).scalar_one()
    assert name == "sales"


def test_tenant_context_does_not_leak_to_the_next_transaction_on_a_pooled_connection(
    migrator_engine: Engine, make_org: OrgFactory
) -> None:
    org = make_org()
    insert_dataset(migrator_engine, org)
    # Pool of exactly one connection: the second unit of work must reuse it.
    engine = create_db_engine(APP_URL, statement_timeout_ms=5_000, pool_size=1)
    engine.pool._max_overflow = 0  # type: ignore[attr-defined]
    factory = create_session_factory(engine)
    try:
        with UnitOfWork(factory, org.id) as uow:
            assert uow.session.execute(text("SELECT count(*) FROM app.datasets")).scalar_one() == 1
        with UnitOfWork(factory, org_id=None) as uow:
            setting = uow.session.execute(
                text("SELECT current_setting('app.current_org_id', true)")
            ).scalar()
            visible = uow.session.execute(text("SELECT count(*) FROM app.datasets")).scalar_one()
    finally:
        engine.dispose()

    assert setting in (None, "")
    assert visible == 0


def test_rolled_back_unit_of_work_persists_nothing(
    app_engine: Engine, make_org: OrgFactory
) -> None:
    org = make_org()
    factory = create_session_factory(app_engine)

    def insert_then_fail() -> None:
        with UnitOfWork(factory, org.id) as uow:
            uow.session.execute(
                text(
                    "INSERT INTO app.data_sources (id, org_id, kind, name) "
                    "VALUES (:id, :org, 'upload', 'temp')"
                ),
                {"id": uuid7(), "org": org.id},
            )
            raise RuntimeError("boom")

    with pytest.raises(RuntimeError, match="boom"):
        insert_then_fail()

    with UnitOfWork(factory, org.id) as uow:
        assert uow.session.execute(text("SELECT count(*) FROM app.data_sources")).scalar_one() == 0
