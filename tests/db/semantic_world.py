"""The semantic-layer test world, shared by the Phase 3b and 3c database tests.

Two small, deterministic CSV files (orders and customers) are uploaded through
the real ingestion pipeline, and a semantic model is defined on them: two
entities, one join, six dimensions and ten metrics. ``oracle`` runs hand-written
SQL as the warehouse owner, as an independent check of compiled queries.
"""

from __future__ import annotations

import datetime as dt
import io
import uuid
from collections.abc import Callable, Iterator, Sequence
from dataclasses import dataclass
from decimal import Decimal
from pathlib import Path
from typing import Any

import psycopg
import pytest
from sqlalchemy import Engine, text
from sqlalchemy.orm import Session, sessionmaker

from insight_engine.core.ids import uuid7
from insight_engine.domain.enums import OrgRole
from insight_engine.iam.context import SecurityContext
from insight_engine.ingestion.pipeline import INGEST_JOB_TYPE, IngestionPipeline, IngestLimits
from insight_engine.ingestion.service import request_upload
from insight_engine.ingestion.storage import LocalFileStorage
from insight_engine.jobs.worker import Worker
from insight_engine.persistence.database import create_session_factory, libpq_url
from insight_engine.persistence.unit_of_work import UnitOfWork
from insight_engine.quality.service import ASSESS_JOB_TYPE, QualityAssessor
from insight_engine.semantic import service as semantic
from insight_engine.semantic.query import QueryResult, QueryService
from insight_engine.semantic.service import MetricDefinition
from insight_engine.sql_safety.execution import ExecutionLimits
from tests.db.conftest import INGEST_URL, QUERY_URL, SeededOrg

OrgFactory = Callable[..., SeededOrg]
TODAY = dt.date(2026, 6, 15)
LIMITS = ExecutionLimits(statement_timeout_ms=10_000, max_rows=1_000)


@pytest.fixture(scope="module")
def query_conninfo() -> str:
    conninfo = libpq_url(QUERY_URL)
    try:
        psycopg.connect(conninfo, connect_timeout=5).close()
    except psycopg.OperationalError as exc:
        pytest.fail(
            "Cannot connect as ie_query. Create the role once with "
            "infra/postgres/changes/2026-12-08-query-role.sql "
            f"({type(exc).__name__})",
            pytrace=False,
        )
    return conninfo


# ----------------------------------------------------------------------------- data

REGIONS = ("North", "South", "East", "West")
STATUSES = ("pending", "paid", "paid", "refunded")  # indexed by i % 4


def customers_csv() -> bytes:
    lines = ["customer_id,region,segment,email"]
    for i in range(1, 9):
        region = "" if i == 8 else REGIONS[(i - 1) % 4]  # one customer without a region
        segment = "Retail" if i % 2 else "Wholesale"
        lines.append(f"C{i:02d},{region},{segment},buyer{i}@example.test")
    return ("\n".join(lines) + "\n").encode()


def orders_csv() -> bytes:
    lines = ["order_id,customer_id,order_date,amount,quantity,status,channel"]
    start = dt.date(2025, 1, 3)
    for i in range(1, 61):
        customer = "C99" if i % 20 == 0 else f"C{(i - 1) % 8 + 1:02d}"  # C99: no such customer
        day = start + dt.timedelta(days=11 * (i - 1))
        amount = f"{(i * 37) % 200 + 10}.{(i * 7) % 100:02d}"
        channel = "" if i % 6 == 0 else ("web", "store")[i % 2]
        lines.append(
            f"{i},{customer},{day.isoformat()},{amount},{i % 5},{STATUSES[i % 4]},{channel}"
        )
    return ("\n".join(lines) + "\n").encode()


# ----------------------------------------------------------------------------- world


@dataclass
class World:
    factory: sessionmaker[Session]
    worker: Worker
    storage: LocalFileStorage
    steward: SecurityContext
    analyst: SecurityContext
    org: SeededOrg
    orders_id: uuid.UUID
    customers_id: uuid.UUID
    service: QueryService

    def run(self, intent: dict[str, Any], who: SecurityContext | None = None) -> QueryResult:
        return self.service.run(who or self.steward, intent)

    def tables(self) -> tuple[str, str, str]:
        """(schema, orders table, customers table) of the current versions."""
        with UnitOfWork(self.factory, self.org.id) as uow:
            model = semantic.load_model(uow.session, self.steward)
        orders, customers = model.entities["orders"].table, model.entities["customers"].table
        assert orders is not None
        assert customers is not None
        return model.schema, orders, customers


def add_member(engine: Engine, org: SeededOrg, role: OrgRole, label: str) -> SecurityContext:
    user_id = uuid7()
    email = f"{label}-{org.slug}@example.test"
    with engine.begin() as conn:
        conn.execute(
            text("INSERT INTO app.users (id, email) VALUES (:id, :e)"), {"id": user_id, "e": email}
        )
        conn.execute(
            text(
                "INSERT INTO app.memberships (id, org_id, user_id, role) "
                "VALUES (:id, :org, :user, :role)"
            ),
            {"id": uuid7(), "org": org.id, "user": user_id, "role": role.value},
        )
    return SecurityContext(org.id, org.slug, "org", user_id, email, role)


def upload(
    world_parts: tuple[Any, ...], context: SecurityContext, content: bytes, name: str
) -> uuid.UUID:
    factory, storage, worker = world_parts
    outcome = request_upload(
        factory,
        storage,
        context,
        filename=f"{name}.csv",
        stream=io.BytesIO(content),
        dataset_name=name,
        sheet=None,
        max_bytes=10_000_000,
    )
    worker.run_until_empty()  # ingestion, then the automatic profile + quality assessment
    return outcome.dataset_id


def define_model(factory: sessionmaker[Session], steward: SecurityContext, w: World) -> None:
    semantic.create_entity(
        factory, steward, dataset_id=w.orders_id, name="orders",
        primary_key="order_id", time_column="order_date",
    )  # fmt: skip
    semantic.create_entity(
        factory, steward, dataset_id=w.customers_id, name="customers", primary_key="customer_id"
    )
    semantic.create_join(
        factory, steward, from_entity="orders", to_entity="customers", from_column="customer_id"
    )
    for entity, name, column in (
        ("orders", "status", "status"),
        ("orders", "channel", "channel"),
        ("orders", "qty", "quantity"),
        ("customers", "region", "region"),
        ("customers", "segment", "segment"),
        ("customers", "email", "email"),
    ):
        semantic.create_dimension(factory, steward, entity=entity, name=name, column=column)
    simple = {
        "revenue": ("sum(amount)", None),
        "order_count": ("count(order_id)", None),
        "avg_amount": ("avg(amount)", None),
        "max_amount": ("max(amount)", None),
        "min_amount": ("min(amount)", None),
        "units": ("sum(quantity)", None),
        "buyers": ("count(distinct customer_id)", None),
        "paid_revenue": ("sum(amount)", "status = 'paid'"),
        "refunded_revenue": ("sum(amount)", "status = 'refunded'"),
    }
    for name, (expression, row_filter) in simple.items():
        semantic.create_metric(
            factory,
            steward,
            name,
            MetricDefinition(expression=expression, entity="orders", filter=row_filter),
        )
    for name, expression in (
        ("avg_price", "revenue / units"),
        ("refund_share", "refunded_revenue / revenue"),
    ):
        semantic.create_metric(
            factory, steward, name, MetricDefinition(expression=expression, kind="derived")
        )


@pytest.fixture
def world(
    make_org: OrgFactory,
    migrator_engine: Engine,
    app_engine: Engine,
    tmp_path: Path,
    query_conninfo: str,
) -> Iterator[World]:
    org = make_org(role=OrgRole.DATA_STEWARD)
    steward = SecurityContext(org.id, org.slug, "org", org.user_id, org.email, OrgRole.DATA_STEWARD)
    analyst = add_member(migrator_engine, org, OrgRole.ANALYST, "analyst")
    factory = create_session_factory(app_engine)
    storage = LocalFileStorage(tmp_path / "storage")
    pipeline = IngestionPipeline(factory, storage, INGEST_URL, IngestLimits(100_000, 100, 0.2))
    worker = Worker(
        factory,
        {INGEST_JOB_TYPE: pipeline, ASSESS_JOB_TYPE: QualityAssessor(factory, INGEST_URL)},
        worker_id="semantic-test",
    )
    parts = (factory, storage, worker)
    w = World(
        factory=factory,
        worker=worker,
        storage=storage,
        steward=steward,
        analyst=analyst,
        org=org,
        orders_id=upload(parts, steward, orders_csv(), "orders"),
        customers_id=upload(parts, steward, customers_csv(), "customers"),
        service=QueryService(factory, QUERY_URL, LIMITS, today=lambda: TODAY),
    )
    define_model(factory, steward, w)
    yield w
    with migrator_engine.begin() as conn:  # the organisation itself is removed by make_org
        conn.execute(
            text("DELETE FROM app.memberships WHERE user_id = :id"), {"id": analyst.user_id}
        )
        conn.execute(text("DELETE FROM app.users WHERE id = :id"), {"id": analyst.user_id})


# ----------------------------------------------------------------------------- oracle

JOINED = "FROM {o} o LEFT JOIN {c} c ON c.customer_id = o.customer_id"


def oracle(w: World, query: str) -> list[tuple[Any, ...]]:
    """Run hand-written SQL as the warehouse owner (never through the compiler)."""
    schema, orders, customers = w.tables()
    text_sql = query.format(
        o=f'"{schema}"."{orders}"', c=f'"{schema}"."{customers}"', joined=JOINED
    ).format(o=f'"{schema}"."{orders}"', c=f'"{schema}"."{customers}"')
    with psycopg.connect(libpq_url(INGEST_URL)) as conn:
        conn.execute("SET TimeZone = 'UTC'")
        return conn.execute(text_sql).fetchall()


def normal(rows: Sequence[Sequence[Any]], *, ordered: bool) -> list[tuple[Any, ...]]:
    def value(v: Any) -> Any:
        if isinstance(v, Decimal | float):
            return round(float(v), 6)
        if isinstance(v, dt.datetime):
            return v.date()
        return v

    out = [tuple(value(v) for v in row) for row in rows]
    if ordered:
        return out
    return sorted(out, key=lambda r: tuple((v is None, str(v)) for v in r))


def by(dims: str, metrics: str, where: str = "", source: str = "FROM {o} o") -> str:
    """Hand-written GROUP BY query: ``dims`` first, then ``metrics`` (like the output)."""
    select = ", ".join(part for part in (dims, metrics) if part)
    depth, count = 0, 1 if dims else 0
    for char in dims:  # count top-level commas only: date_trunc('day', x) is one column
        depth += {"(": 1, ")": -1}.get(char, 0)
        count += char == "," and depth == 0
    group = f" GROUP BY {', '.join(str(i) for i in range(1, count + 1))}" if count else ""
    return f"SELECT {select} {source}{' WHERE ' + where if where else ''}{group}"


REV = "sum(o.amount)"
