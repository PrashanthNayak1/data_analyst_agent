"""Phase 3b against real PostgreSQL: the semantic layer end to end.

Exit criteria checked here (docs/planning/phase-03-proposal.md section 4):

- compiled queries return exactly what hand-written SQL returns (33 intents);
- execution is read-only *in the database*, even when the compiler is bypassed;
- one organisation's reader role cannot read another organisation's warehouse,
  and ``ie_query`` without ``SET ROLE`` can read nothing at all;
- fan-out is refused when the model is defined; PII is masked in results;
- every query attempt leaves a ``query_audit`` row; metric versions are immutable.

Requires the ``ie_query`` role (infra/postgres/changes/2026-12-08-query-role.sql).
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
from psycopg import sql
from sqlalchemy import Engine, text
from sqlalchemy.orm import Session, sessionmaker

from insight_engine.catalog import service as catalog
from insight_engine.catalog.pii import MASK
from insight_engine.core.errors import (
    ConflictError,
    NotFoundError,
    PermissionDeniedError,
    QueryFailedError,
    QueryRejectedError,
    ValidationFailedError,
)
from insight_engine.core.ids import uuid7
from insight_engine.domain.enums import DatasetPermissionLevel, OrgRole
from insight_engine.iam.context import SecurityContext
from insight_engine.ingestion.naming import reader_role_for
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
from insight_engine.sql_safety.execution import ExecutionLimits, execute_read_only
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
CASES: list[tuple[str, dict[str, Any], str, bool]] = [
    # (id, intent, hand-written SQL, ordered?)
    ("total revenue", {"metrics": ["revenue"]}, by("", REV), False),
    ("order count", {"metrics": ["order_count"]}, by("", "count(o.order_id)"), False),
    ("average", {"metrics": ["avg_amount"]}, by("", "avg(o.amount)"), False),
    (
        "min and max",
        {"metrics": ["min_amount", "max_amount"]},
        by("", "min(o.amount), max(o.amount)"),
        False,
    ),
    ("units", {"metrics": ["units"]}, by("", "sum(o.quantity)"), False),
    (
        "count distinct by segment",
        {"metrics": ["buyers"], "dimensions": ["segment"]},
        by("c.segment", "count(DISTINCT o.customer_id)", source="{joined}"),
        False,
    ),
    (
        "metric with a row filter",
        {"metrics": ["paid_revenue"]},
        by("", "sum(o.amount) FILTER (WHERE o.status = 'paid')"),
        False,
    ),
    ("by status", {"metrics": ["revenue"], "dimensions": ["status"]}, by("o.status", REV), False),
    (
        "by a joined dimension (orphans and missing regions group as NULL)",
        {"metrics": ["revenue"], "dimensions": ["region"]},
        by("c.region", REV, source="{joined}"),
        False,
    ),
    (
        "two joined dimensions",
        {"metrics": ["revenue", "order_count"], "dimensions": ["region", "segment"]},
        by("c.region, c.segment", f"{REV}, count(o.order_id)", source="{joined}"),
        False,
    ),
    (
        "two base dimensions",
        {"metrics": ["revenue", "order_count"], "dimensions": ["status", "channel"]},
        by("o.status, o.channel", f"{REV}, count(o.order_id)"),
        False,
    ),
    *[
        (
            f"{grain} grain",
            {"metrics": ["revenue"], "time_grain": grain},
            by(f"date_trunc('{grain}', o.order_date)::date", REV),
            False,
        )
        for grain in ("day", "week", "month", "quarter", "year")
    ],
    (
        "absolute range by day",
        {
            "metrics": ["order_count"],
            "time_grain": "day",
            "time_range": {"start": "2025-03-01", "end": "2025-04-01"},
        },
        by(
            "o.order_date",
            "count(o.order_id)",
            "o.order_date >= '2025-03-01' AND o.order_date < '2025-04-01'",
        ),
        False,
    ),
    (
        "last quarter (today 2026-06-15)",
        {"metrics": ["revenue"], "time_range": {"relative": "last_quarter"}},
        by("", REV, "o.order_date >= '2026-01-01' AND o.order_date < '2026-04-01'"),
        False,
    ),
    (
        "this year by month",
        {"metrics": ["revenue"], "time_grain": "month", "time_range": {"relative": "this_year"}},
        by(
            "date_trunc('month', o.order_date)::date",
            REV,
            "o.order_date >= '2026-01-01' AND o.order_date < '2027-01-01'",
        ),
        False,
    ),
    (
        "year to date (includes today)",
        {"metrics": ["order_count"], "time_range": {"relative": "year_to_date"}},
        by(
            "", "count(o.order_id)", "o.order_date >= '2026-01-01' AND o.order_date <= '2026-06-15'"
        ),
        False,
    ),
    *[
        (
            f"filter {op}",
            {
                "metrics": ["revenue"],
                "dimensions": ["status"],
                "filters": [{"dimension": "status", "op": op, "value": value}],
            },
            by("o.status", REV, condition),
            False,
        )
        for op, value, condition in (
            ("eq", "paid", "o.status = 'paid'"),
            ("ne", "paid", "o.status <> 'paid'"),
            ("in", ["paid", "refunded"], "o.status IN ('paid', 'refunded')"),
            ("not_in", ["paid", "refunded"], "o.status NOT IN ('paid', 'refunded')"),
        )
    ],
    *[
        (
            f"numeric filter {op}",
            {
                "metrics": ["order_count"],
                "dimensions": ["qty"],
                "filters": [{"dimension": "qty", "op": op, "value": value}],
            },
            by("o.quantity", "count(o.order_id)", condition),
            False,
        )
        for op, value, condition in (
            ("gt", 2, "o.quantity > 2"),
            ("gte", 2, "o.quantity >= 2"),
            ("lt", 2, "o.quantity < 2"),
            ("lte", 2, "o.quantity <= 2"),
            ("between", [1, 3], "o.quantity BETWEEN 1 AND 3"),
        )
    ],
    (
        "is null",
        {"metrics": ["order_count"], "filters": [{"dimension": "channel", "op": "is_null"}]},
        by("", "count(o.order_id)", "o.channel IS NULL"),
        False,
    ),
    (
        "is not null",
        {
            "metrics": ["order_count"],
            "dimensions": ["channel"],
            "filters": [{"dimension": "channel", "op": "is_not_null"}],
        },
        by("o.channel", "count(o.order_id)", "o.channel IS NOT NULL"),
        False,
    ),
    (
        "filter on a joined dimension",
        {
            "metrics": ["revenue"],
            "dimensions": ["segment"],
            "filters": [{"dimension": "region", "op": "eq", "value": "North"}],
        },
        by("c.segment", REV, "c.region = 'North'", source="{joined}"),
        False,
    ),
    (
        "derived metric with safe division",
        {"metrics": ["avg_price"], "dimensions": ["status"]},
        by("o.status", "sum(o.amount)::numeric / NULLIF(sum(o.quantity), 0)"),
        False,
    ),
    (
        "derived metric over filtered metrics, joined",
        {"metrics": ["refund_share"], "dimensions": ["region"]},
        by(
            "c.region",
            "(sum(o.amount) FILTER (WHERE o.status = 'refunded'))::numeric "
            "/ NULLIF(sum(o.amount), 0)",
            source="{joined}",
        ),
        False,
    ),
    (
        "filtered and plain metrics side by side",
        {"metrics": ["revenue", "paid_revenue", "order_count"], "dimensions": ["segment"]},
        by(
            "c.segment",
            f"{REV}, sum(o.amount) FILTER (WHERE o.status = 'paid'), count(o.order_id)",
            source="{joined}",
        ),
        False,
    ),
    (
        "row filter, query filter and time range together",
        {
            "metrics": ["paid_revenue"],
            "dimensions": ["channel"],
            "filters": [{"dimension": "channel", "op": "eq", "value": "web"}],
            "time_range": {"start": "2025-06-01", "end": "2026-06-01"},
        },
        by(
            "o.channel",
            "sum(o.amount) FILTER (WHERE o.status = 'paid')",
            "o.channel = 'web' AND o.order_date >= '2025-06-01' AND o.order_date < '2026-06-01'",
        ),
        False,
    ),
    (
        "top 2 by revenue",
        {
            "metrics": ["revenue"],
            "dimensions": ["status"],
            "order_by": [{"field": "revenue", "direction": "desc"}],
            "limit": 2,
        },
        by("o.status", REV) + " ORDER BY 2 DESC NULLS LAST, 1 ASC NULLS LAST LIMIT 2",
        True,
    ),
    (
        "ordered by a dimension with a limit",
        {
            "metrics": ["order_count"],
            "dimensions": ["qty"],
            "order_by": [{"field": "qty", "direction": "asc"}],
            "limit": 3,
        },
        by("o.quantity", "count(o.order_id)") + " ORDER BY 1 ASC NULLS LAST LIMIT 3",
        True,
    ),
    (
        "time series is ordered by period",
        {"metrics": ["revenue"], "time_grain": "quarter"},
        by("date_trunc('quarter', o.order_date)::date", REV) + " ORDER BY 1",
        True,
    ),
]


def test_compiled_results_match_hand_written_sql(world: World) -> None:
    assert len(CASES) >= 30
    mismatches = []
    for case_id, intent, expected_sql, ordered in CASES:
        result = world.run(intent)
        actual = normal(result.rows, ordered=ordered)
        expected = normal(oracle(world, expected_sql), ordered=ordered)
        if actual != expected:
            mismatches.append(f"{case_id}:\n  got      {actual}\n  expected {expected}")
    assert not mismatches, "\n".join(mismatches)


def test_fiscal_year_buckets_and_ranges(world: World) -> None:
    semantic.set_fiscal_year_start(world.factory, world.steward, 4)  # fiscal year starts in April
    shifted = (
        "(date_trunc('{grain}', o.order_date - interval '3 months') + interval '3 months')::date"
    )
    for grain in ("quarter", "year"):
        result = world.run({"metrics": ["revenue"], "time_grain": grain})
        expected = oracle(world, by(shifted.format(grain=grain), REV))
        assert normal(result.rows, ordered=False) == normal(expected, ordered=False)
    # Fiscal year 2026 runs 2026-04-01 .. 2027-04-01; its first period starts in April.
    result = world.run(
        {"metrics": ["order_count"], "time_grain": "year", "time_range": {"relative": "this_year"}}
    )
    assert result.time_window == (dt.date(2026, 4, 1), dt.date(2027, 4, 1))
    assert [row[0] for row in result.rows] == [dt.date(2026, 4, 1)]


# ----------------------------------------------------------------------------- model rules


def test_fan_out_is_refused_when_the_model_is_defined(world: World) -> None:
    # customer_id repeats in orders, so it cannot be a primary key a join could point at.
    with pytest.raises(ValidationFailedError, match="fan-out"):
        semantic.create_entity(
            world.factory,
            world.steward,
            dataset_id=world.orders_id,
            name="orders_by_customer",
            primary_key="customer_id",
        )
    # Analysts may query the model but not change it.
    with pytest.raises(PermissionDeniedError):
        semantic.create_metric(
            world.factory,
            world.analyst,
            "my_metric",
            MetricDefinition(expression="sum(amount)", entity="orders"),
        )


def test_metric_versions_are_immutable(world: World, migrator_engine: Engine) -> None:
    first = world.run({"metrics": ["revenue"]})
    v2 = semantic.update_metric(
        world.factory,
        world.steward,
        "revenue",
        MetricDefinition(expression="sum(amount)", entity="orders", filter="status <> 'refunded'"),
    )
    assert v2.version_no == 2
    same = semantic.update_metric(
        world.factory,
        world.steward,
        "revenue",
        MetricDefinition(expression="SUM(amount)", entity="orders", filter="status != 'refunded'"),
    )
    assert same.id == v2.id  # same meaning, so no new version

    second = world.run({"metrics": ["revenue"]})
    assert second.metric_version_ids == (v2.id,)
    assert first.metric_version_ids != second.metric_version_ids
    expected = oracle(world, by("", "sum(o.amount) FILTER (WHERE o.status <> 'refunded')"))
    assert normal(second.rows, ordered=False) == normal(expected, ordered=False)
    with migrator_engine.connect() as conn:
        versions = conn.execute(
            text(
                "SELECT v.version_no FROM app.metric_versions v JOIN app.metrics m "
                "ON m.id = v.metric_id WHERE m.org_id = :org AND m.name = 'revenue' ORDER BY 1"
            ),
            {"org": world.org.id},
        ).scalars()
        assert list(versions) == [1, 2]


# ----------------------------------------------------------------------------- permissions


def test_pii_is_masked_for_non_stewards(world: World) -> None:
    intent = {"metrics": ["order_count"], "dimensions": ["email"]}
    seen = world.run(intent)
    assert {row[0] for row in seen.rows} >= {"buyer1@example.test"}
    masked = world.run(intent, who=world.analyst)
    assert [c.masked for c in masked.columns] == [True, False]
    assert {row[0] for row in masked.rows} <= {MASK, None}
    assert [row[1] for row in masked.rows] == [row[1] for row in seen.rows]
    with pytest.raises(QueryRejectedError, match="personal data"):
        world.run(
            {
                "metrics": ["order_count"],
                "filters": [{"dimension": "email", "op": "eq", "value": "buyer1@example.test"}],
            },
            who=world.analyst,
        )


def test_hidden_datasets_are_absent_from_the_model(world: World) -> None:
    catalog.set_grant(
        world.factory,
        world.steward,
        world.customers_id,
        world.steward.user_id,
        DatasetPermissionLevel.OWNER,
    )
    with UnitOfWork(world.factory, world.org.id) as uow:
        model = semantic.load_model(uow.session, world.analyst)
    assert "customers" not in model.entities
    assert {"region", "segment", "email"}.isdisjoint(model.dimensions)
    assert world.run({"metrics": ["revenue"], "dimensions": ["status"]}, who=world.analyst).rows
    with pytest.raises(QueryRejectedError, match="Unknown dimension 'region'"):
        world.run({"metrics": ["revenue"], "dimensions": ["region"]}, who=world.analyst)


# ----------------------------------------------------------------------------- execution safety


def test_execution_is_read_only_in_the_database(world: World, query_conninfo: str) -> None:
    schema, orders, _ = world.tables()
    role = reader_role_for(schema)
    for statement in (
        f'INSERT INTO "{schema}"."{orders}" (order_id) VALUES (999)',  # noqa: S608 - own names
        f'DELETE FROM "{schema}"."{orders}"',  # noqa: S608 - own names
        f'CREATE TABLE "{schema}".sneaky (i int)',
        "CREATE TEMP TABLE sneaky (i int)",
    ):
        with pytest.raises(QueryFailedError) as caught:
            execute_read_only(query_conninfo, role, statement, {}, LIMITS)
        assert "read-only transaction" in (caught.value.detail or "")
    assert len(oracle(world, "SELECT 1 FROM {o}")) == 60  # nothing changed


def test_tenants_cannot_read_each_other(
    world: World, make_org: OrgFactory, tmp_path: Path, query_conninfo: str
) -> None:
    other = make_org(role=OrgRole.DATA_STEWARD)
    other_steward = SecurityContext(
        other.id, other.slug, "org", other.user_id, other.email, OrgRole.DATA_STEWARD
    )
    upload((world.factory, world.storage, world.worker), other_steward, b"id\n1\n", "secret")
    with UnitOfWork(world.factory, other.id) as uow:
        other_model = semantic.load_model(uow.session, other_steward)
        other_table = uow.session.execute(
            text(
                "SELECT v.warehouse_table FROM app.datasets d JOIN app.dataset_versions v "
                "ON v.id = d.current_version_id WHERE d.name = 'secret'"
            )
        ).scalar_one()
    schema, orders, _ = world.tables()
    theirs = f'SELECT * FROM "{other_model.schema}"."{other_table}"'  # noqa: S608 - own names

    # Org A's reader role cannot read org B's warehouse.
    with pytest.raises(QueryFailedError) as caught:
        execute_read_only(query_conninfo, reader_role_for(schema), theirs, {}, LIMITS)
    assert "permission denied" in (caught.value.detail or "")
    # Nor can ie_query switch to an application role. (It *may* switch to every
    # organisation's reader role: choosing the right one is the service's job,
    # from the caller's security context - see QueryService.run.)
    with pytest.raises(QueryFailedError) as caught:
        execute_read_only(query_conninfo, "ie_app", "SELECT 1", {}, LIMITS)
    assert "permission denied" in (caught.value.detail or "")

    # ie_query itself (NOINHERIT, no SET ROLE) reads nothing: not warehouses, not the app schema.
    with psycopg.connect(query_conninfo, autocommit=True) as conn:
        for statement in (
            f'SELECT * FROM "{schema}"."{orders}"',  # noqa: S608 - own names
            theirs,
            "SELECT * FROM app.organizations",
        ):
            with pytest.raises(psycopg.errors.InsufficientPrivilege):
                conn.execute(sql.SQL(statement))


def test_timeouts_and_truncation(world: World, query_conninfo: str) -> None:
    schema, _, _ = world.tables()
    with pytest.raises(QueryFailedError, match=r"longer than 0\.2 s"):
        execute_read_only(
            query_conninfo,
            reader_role_for(schema),
            "SELECT pg_sleep(2)",
            {},
            ExecutionLimits(statement_timeout_ms=200, max_rows=10),
        )
    small = QueryService(
        world.factory, QUERY_URL, ExecutionLimits(10_000, max_rows=5), today=lambda: TODAY
    )
    result = small.run(world.steward, {"metrics": ["revenue"], "time_grain": "day"})
    assert result.truncated
    assert len(result.rows) == 5
    assert [r[0] for r in result.rows] == sorted(r[0] for r in result.rows)


# ----------------------------------------------------------------------------- audit


def test_every_attempt_is_audited(world: World, migrator_engine: Engine) -> None:
    ok = world.run({"metrics": ["revenue"], "dimensions": ["status"]})
    with pytest.raises(QueryRejectedError):
        world.run({"metrics": ["profit"]})
    with pytest.raises(ValidationFailedError):
        world.run({"metrics": []})
    # A failure in the database: the warehouse table disappears after the model was loaded.
    schema, orders, _ = world.tables()
    with psycopg.connect(libpq_url(INGEST_URL), autocommit=True) as conn:
        conn.execute(
            sql.SQL("ALTER TABLE {}.{} RENAME TO gone").format(
                sql.Identifier(schema), sql.Identifier(orders)
            )
        )
    with pytest.raises(QueryFailedError):
        world.run({"metrics": ["revenue"]})

    with migrator_engine.connect() as conn:
        rows = conn.execute(
            text(
                "SELECT id, status, sql_hash, row_count, error, user_id, metric_version_ids "
                "FROM app.query_audit WHERE org_id = :org ORDER BY id"
            ),
            {"org": world.org.id},
        ).all()
    assert [r.status for r in rows] == ["succeeded", "rejected", "rejected", "failed"]
    assert rows[0].id == ok.query_id
    assert rows[0].sql_hash == ok.sql_hash
    assert rows[0].row_count == len(ok.rows)
    assert len(rows[0].metric_version_ids) == 1
    assert "Unknown metric 'profit'" in rows[1].error
    assert rows[2].sql_hash is None
    assert "does not exist" in rows[3].error
    assert {r.user_id for r in rows} == {world.steward.user_id}
    # Append-only for the application: history cannot be edited.
    with (
        pytest.raises(Exception, match="permission denied"),
        UnitOfWork(world.factory, world.org.id) as uow,
    ):
        uow.session.execute(text("UPDATE app.query_audit SET error = 'x'"))


def test_ie_query_has_no_write_or_create_rights(query_conninfo: str) -> None:
    with psycopg.connect(query_conninfo, autocommit=True) as conn:
        row = conn.execute(
            "SELECT rolsuper, rolinherit, rolcreatedb, rolcreaterole "
            "FROM pg_roles WHERE rolname = current_user"
        ).fetchone()
        assert row == (False, False, False, False)
        with pytest.raises(psycopg.errors.InsufficientPrivilege):
            conn.execute("CREATE SCHEMA sneaky")


def test_model_definitions_are_validated(world: World) -> None:
    f, st = world.factory, world.steward

    def metric(name: str, expression: str, **kwargs: Any) -> None:
        semantic.create_metric(f, st, name, MetricDefinition(expression=expression, **kwargs))

    bad: list[tuple[type[Exception], str, Callable[[], object]]] = [
        # entities
        (ValidationFailedError, "Unknown column", lambda: semantic.create_entity(
            f, st, dataset_id=world.orders_id, name="o2", primary_key="nope")),
        (ValidationFailedError, "not a date", lambda: semantic.create_entity(
            f, st, dataset_id=world.orders_id, name="o2", primary_key="order_id",
            time_column="amount")),
        (ConflictError, "already exists", lambda: semantic.create_entity(
            f, st, dataset_id=world.orders_id, name="o2", primary_key="order_id")),
        # joins
        (NotFoundError, "not found", lambda: semantic.create_join(
            f, st, from_entity="orders", to_entity="nowhere", from_column="customer_id")),
        (ValidationFailedError, "itself", lambda: semantic.create_join(
            f, st, from_entity="orders", to_entity="orders", from_column="order_id")),
        (ValidationFailedError, "Unknown column", lambda: semantic.create_join(
            f, st, from_entity="orders", to_entity="customers", from_column="nope")),
        (ValidationFailedError, "cannot be compared", lambda: semantic.create_join(
            f, st, from_entity="orders", to_entity="customers", from_column="order_id")),
        # dimensions
        (ValidationFailedError, "Unknown column", lambda: semantic.create_dimension(
            f, st, entity="orders", name="d", column="nope")),
        (ConflictError, "metric named 'revenue'", lambda: semantic.create_dimension(
            f, st, entity="orders", name="revenue", column="status")),
        (ConflictError, "already exists", lambda: semantic.create_dimension(
            f, st, entity="orders", name="status", column="status")),
        (ValidationFailedError, "synonyms", lambda: semantic.create_dimension(
            f, st, entity="orders", name="d", column="status",
            synonyms=[f"s{i}" for i in range(30)])),
        # metrics
        (ConflictError, "dimension named 'status'", lambda: metric(
            "status", "count(order_id)", entity="orders")),
        (ValidationFailedError, "needs an entity", lambda: metric("m", "sum(amount)")),
        (ValidationFailedError, "Unknown column", lambda: metric(
            "m", "sum(nope)", entity="orders")),
        (ValidationFailedError, "Unknown column", lambda: metric(
            "m", "sum(amount)", entity="orders", filter="nope = 1")),
        (ValidationFailedError, "kind must be", lambda: metric("m", "revenue", kind="weird")),
        (ValidationFailedError, "filters from their parts", lambda: metric(
            "m", "revenue / units", kind="derived", filter="status = 'paid'")),
        (ValidationFailedError, "Unknown metric", lambda: metric(
            "m", "revenue / nothing", kind="derived")),
        (ValidationFailedError, "one entity", lambda: metric(
            "m", "revenue / customer_total", kind="derived")),
        (ValidationFailedError, "reference itself", lambda: semantic.update_metric(
            f, st, "avg_price", MetricDefinition(expression="avg_price / units", kind="derived"))),
        (ValidationFailedError, "depend on itself", lambda: semantic.update_metric(
            f, st, "avg_price", MetricDefinition(expression="wrapped / units", kind="derived"))),
        (NotFoundError, "not found", lambda: semantic.update_metric(
            f, st, "nothing", MetricDefinition(expression="sum(amount)", entity="orders"))),
        (ValidationFailedError, "cannot move", lambda: semantic.update_metric(
            f, st, "revenue", MetricDefinition(expression="count(customer_id)",
                                               entity="customers"))),
        (ValidationFailedError, "month 1-12", lambda: semantic.set_fiscal_year_start(f, st, 13)),
    ]  # fmt: skip
    metric("customer_total", "count(customer_id)", entity="customers")
    metric("wrapped", "avg_price + revenue", kind="derived")  # wrapped -> avg_price
    problems = []
    for error, message, call in bad:
        try:
            call()
            problems.append(f"no error, expected {message!r}")
        except error as exc:
            if message not in str(exc):
                problems.append(f"expected {message!r}, got {exc}")
    assert not problems, "\n".join(problems)
