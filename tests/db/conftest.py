"""Fixtures for tests that need the real PostgreSQL test database (D-20).

Start the database first:  docker compose up -d postgres

Tests here run against ``insight_engine_test`` - never the development
database. The schema is rebuilt from migrations once per test session
(downgrade to base, upgrade to head), so migrations are exercised every run.

Data isolation: tests create organisations with unique slugs and delete them
afterwards; ``ON DELETE CASCADE`` removes everything they own.
"""

from __future__ import annotations

import os
import uuid
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from pathlib import Path

import psycopg
import pytest
from alembic import command
from alembic.config import Config
from psycopg import sql
from sqlalchemy import Engine, text
from sqlalchemy.exc import OperationalError

from insight_engine.core.ids import uuid7
from insight_engine.domain.enums import OrgRole
from insight_engine.ingestion.naming import reader_role_for
from insight_engine.persistence.database import create_db_engine, libpq_url
from insight_engine.persistence.seed import warehouse_schema_for

# Read at import time: the root conftest clears IE_* variables for each test.
APP_URL = os.environ.get(
    "IE_TEST_DATABASE_URL",
    "postgresql+psycopg://ie_app:ie_app_dev_password@127.0.0.1:5432/insight_engine_test",
)
MIGRATOR_URL = os.environ.get(
    "IE_TEST_MIGRATION_DATABASE_URL",
    "postgresql+psycopg://ie_migrator:ie_migrator_dev_password@127.0.0.1:5432/insight_engine_test",
)
INGEST_URL = os.environ.get(
    "IE_TEST_INGEST_DATABASE_URL",
    "postgresql+psycopg://ie_ingest:ie_ingest_dev_password@127.0.0.1:5432/insight_engine_test",
)
QUERY_URL = os.environ.get(
    "IE_TEST_QUERY_DATABASE_URL",
    "postgresql+psycopg://ie_query:ie_query_dev_password@127.0.0.1:5432/insight_engine_test",
)
ROOT = Path(__file__).resolve().parents[2]


def pytest_collection_modifyitems(items: list[pytest.Item]) -> None:
    for item in items:
        if "tests/db/" in item.nodeid.replace("\\", "/"):
            item.add_marker(pytest.mark.db)


def alembic_config(url: str = MIGRATOR_URL) -> Config:
    cfg = Config(str(ROOT / "alembic.ini"))
    cfg.attributes["database_url"] = url
    cfg.attributes["skip_logging_config"] = True
    return cfg


@pytest.fixture(scope="session")
def migrator_engine() -> Iterator[Engine]:
    engine = create_db_engine(MIGRATOR_URL, statement_timeout_ms=30_000, pool_size=2)
    try:
        with engine.connect() as conn:
            conn.execute(text("SELECT 1"))
    except OperationalError as exc:
        pytest.fail(
            "PostgreSQL test database is not reachable. Start it with "
            "'docker compose up -d postgres', or deselect these tests with -m 'not db'. "
            f"({type(exc.orig).__name__})",
            pytrace=False,
        )
    command.downgrade(alembic_config(), "base")
    command.upgrade(alembic_config(), "head")
    yield engine
    engine.dispose()


@pytest.fixture(scope="session")
def app_engine(migrator_engine: Engine) -> Iterator[Engine]:
    """Connects as ie_app - the role row-level security applies to."""
    engine = create_db_engine(APP_URL, statement_timeout_ms=30_000, pool_size=2)
    yield engine
    engine.dispose()


@dataclass(frozen=True)
class SeededOrg:
    id: uuid.UUID
    slug: str
    user_id: uuid.UUID
    email: str


@pytest.fixture
def make_org(migrator_engine: Engine) -> Iterator[Callable[..., SeededOrg]]:
    """Factory: create a committed organisation with one member; removed after the test."""
    created: list[uuid.UUID] = []
    created_users: list[uuid.UUID] = []

    def _make(role: OrgRole = OrgRole.ANALYST, user_status: str = "active") -> SeededOrg:
        slug = f"t-{uuid.uuid4().hex[:12]}"
        org_id, user_id = uuid7(), uuid7()
        email = f"{slug}@example.test"
        with migrator_engine.begin() as conn:
            conn.execute(
                text(
                    "INSERT INTO app.organizations (id, slug, name, warehouse_schema) "
                    "VALUES (:id, :slug, :name, :schema)"
                ),
                {
                    "id": org_id,
                    "slug": slug,
                    "name": f"Org {slug}",
                    "schema": warehouse_schema_for(slug),
                },
            )
            conn.execute(
                text("INSERT INTO app.users (id, email, status) VALUES (:id, :email, :status)"),
                {"id": user_id, "email": email, "status": user_status},
            )
            conn.execute(
                text(
                    "INSERT INTO app.memberships (id, org_id, user_id, role) "
                    "VALUES (:id, :org, :user, :role)"
                ),
                {"id": uuid7(), "org": org_id, "user": user_id, "role": role.value},
            )
        created.append(org_id)
        created_users.append(user_id)
        return SeededOrg(id=org_id, slug=slug, user_id=user_id, email=email)

    yield _make

    drop_warehouses([warehouse_schema_for_id(migrator_engine, o) for o in created])
    with migrator_engine.begin() as conn:
        for org_id in created:
            conn.execute(text("DELETE FROM app.organizations WHERE id = :id"), {"id": org_id})
        for user_id in created_users:
            conn.execute(text("DELETE FROM app.users WHERE id = :id"), {"id": user_id})


def warehouse_schema_for_id(engine: Engine, org_id: uuid.UUID) -> str:
    with engine.connect() as conn:
        schema: str = conn.execute(
            text("SELECT warehouse_schema FROM app.organizations WHERE id = :id"), {"id": org_id}
        ).scalar_one()
    return schema


def drop_warehouses(schemas: list[str]) -> None:
    """Remove warehouse schemas and reader roles created by tests (as their owner)."""
    with psycopg.connect(libpq_url(INGEST_URL), autocommit=True) as conn:
        for schema in schemas:
            conn.execute(sql.SQL("DROP SCHEMA IF EXISTS {} CASCADE").format(sql.Identifier(schema)))
            conn.execute(
                sql.SQL("DROP ROLE IF EXISTS {}").format(sql.Identifier(reader_role_for(schema)))
            )


def insert_dataset(engine: Engine, org: SeededOrg, name: str = "sales") -> uuid.UUID:
    """Insert a data source + dataset for an organisation (as the owner role)."""
    source_id, dataset_id = uuid7(), uuid7()
    with engine.begin() as conn:
        conn.execute(
            text(
                "INSERT INTO app.data_sources (id, org_id, kind, name) "
                "VALUES (:id, :org, 'upload', :name)"
            ),
            {"id": source_id, "org": org.id, "name": f"{name}-source"},
        )
        conn.execute(
            text(
                "INSERT INTO app.datasets (id, org_id, source_id, name, warehouse_view) "
                "VALUES (:id, :org, :src, :name, :view)"
            ),
            {"id": dataset_id, "org": org.id, "src": source_id, "name": name, "view": name},
        )
    return dataset_id


# Fixtures of the semantic-layer world (Phase 3b/3c), registered here so every
# database test module can use them. Imported last: that module reads the URLs above.
from tests.db.semantic_world import query_conninfo, world  # noqa: E402, F401
