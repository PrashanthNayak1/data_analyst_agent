"""Pure tests for the semantic layer: expression allowlist, intents, time, joins, compiler.

The compiler needs no database: it turns a model snapshot and an intent into
SQL text. These tests pin that text (snapshot tests) and its determinism; the
database tests in tests/db/test_semantic.py check that the SQL computes the
right numbers.
"""

from __future__ import annotations

import datetime as dt
import uuid
from collections.abc import Mapping

import pytest
from pydantic import ValidationError
from sqlglot import exp

from insight_engine.core.errors import QueryRejectedError, ValidationFailedError
from insight_engine.semantic import expressions
from insight_engine.semantic.compiler import CompiledQuery, compile_intent, quote
from insight_engine.semantic.intent import QueryIntent, TimeRange, period_start, resolve
from insight_engine.semantic.model import (
    DimensionDef,
    EntityDef,
    JoinDef,
    MetricDef,
    SemanticModel,
    join_paths,
)

TODAY = dt.date(2026, 5, 10)

# ----------------------------------------------------------------------------- expressions


@pytest.mark.parametrize(
    "text",
    [
        "sum(revenue)",
        "sum(revenue) - sum(discount)",
        "count(*)",
        "count(distinct customer_id)",
        "avg(qty) / nullif(count(*), 0)",
        "sum(case when status = 'done' then revenue else 0 end)",
        "coalesce(sum(a), 0) * 1.5",
        "round(abs(sum(a)), 2)",
        "max(a) - min(a)",
        "sum(cast(a as numeric))",
        "sum(case when status in ('a', 'b') and not region is null then 1 else 0 end)",
        "sum(case when x between 1 and 5 then 1 end)",
        "sum(case when name like 'A%' then 1 end) % 7",
    ],
)
def test_allowed_simple_expressions(text: str) -> None:
    expressions.parse_simple(text)


@pytest.mark.parametrize(
    ("text", "message"),
    [
        ("pg_sleep(1)", "function pg_sleep() is not allowed"),
        ("sum(t.revenue)", "use plain column names"),
        ("sum(x); drop table t", "comments and ';'"),
        ("sum(x) -- hidden", "comments and ';'"),
        ("sum(x) /* hidden */", "comments and ';'"),
        ("(select sum(x) from t)", "Subquery is not allowed"),
        ("sum(x) + (select 1)", "is not allowed"),
        ("revenue", "needs an aggregate"),
        ("sum(sum(x))", "cannot be nested"),
        ("sum(x) + y", "must be inside an aggregate"),
        ("sum(cast(x as text))", "only casts to numeric"),
        ("count(x) filter (where y > 1)", "is not allowed"),
        ("sum(x) over ()", "is not allowed"),
        ("sum(case when x in (select 1) then 1 end)", "IN needs a list"),
        ("current_user", "is not allowed"),
        ("sum(lower(x))", "is not allowed"),
        ("sum(x::text)", "only casts to numeric"),
        ("", "it is empty"),
        ("sum(" + "x + " * 120 + "x)", "more than 200 parts"),
        ("x" * 2001, "longer than 2000"),
        ("sum(x", "cannot be parsed"),
    ],
)
def test_rejected_simple_expressions(text: str, message: str) -> None:
    with pytest.raises(
        ValidationFailedError, match=message.replace("(", r"\(").replace(")", r"\)")
    ):
        expressions.parse_simple(text)


def test_derived_and_filter_rules() -> None:
    assert expressions.parse_derived("net / orders * 100").columns == {"net", "orders"}
    for bad in ("sum(net)", "case when a > 1 then a end", "1 + 2"):
        with pytest.raises(ValidationFailedError):
            expressions.parse_derived(bad)
    assert expressions.parse_filter("status = 'done' and qty > 0").columns == {"status", "qty"}
    for bad in ("sum(x) > 1", "qty + 1"):
        with pytest.raises(ValidationFailedError):
            expressions.parse_filter(bad)


def test_canonical_form_and_hash_ignore_formatting() -> None:
    a = expressions.parse_simple("SUM( revenue )  -  sum(discount)")
    b = expressions.parse_simple("sum(revenue)-sum(discount)")
    assert a.canonical == b.canonical == "SUM(revenue) - SUM(discount)"
    assert expressions.definition_hash("simple", a.canonical, None) == expressions.definition_hash(
        "simple", b.canonical, None
    )
    assert expressions.definition_hash("simple", a.canonical, None) != expressions.definition_hash(
        "simple", a.canonical, "x = 1"
    )


def _qualify(name: str) -> exp.Expr:
    return exp.column(name, table="t0", quoted=True)


def test_rendering_adds_filter_and_safe_division() -> None:
    rendered = expressions.render_simple(
        expressions.parse_simple("sum(a) / (sum(b) / count(*))"),
        _qualify,
        expressions.parse_filter("s = 'x'"),
    )
    sql = expressions.to_sql(rendered)
    assert sql.count("NULLIF(") == 2  # both divisions, including the nested one
    assert sql.count("FILTER(WHERE") == 3  # every aggregate
    assert sql.startswith('CAST(SUM("t0"."a")')
    lone = expressions.render_simple(
        expressions.parse_simple("count(*)"), _qualify, expressions.parse_filter("s = 'x'")
    )
    assert expressions.to_sql(lone) == 'COUNT(*) FILTER(WHERE "t0"."s" = \'x\')'


# ----------------------------------------------------------------------------- intents and time


@pytest.mark.parametrize(
    "bad",
    [
        {"metrics": []},
        {"metrics": ["Revenue"]},  # names are lower-case identifiers
        {"metrics": ["a; drop"]},
        {"metrics": ["a", "a"]},
        {"metrics": ["a"], "dimensions": ["a"]},
        {"metrics": ["a"], "filters": [{"dimension": "d", "op": "eq"}]},
        {"metrics": ["a"], "filters": [{"dimension": "d", "op": "in", "value": "x"}]},
        {"metrics": ["a"], "filters": [{"dimension": "d", "op": "between", "value": [1]}]},
        {"metrics": ["a"], "filters": [{"dimension": "d", "op": "is_null", "value": 1}]},
        {"metrics": ["a"], "filters": [{"dimension": "d", "op": "like", "value": "x"}]},
        {"metrics": ["a"], "time_range": {}},
        {"metrics": ["a"], "time_range": {"relative": "this_year", "start": "2026-01-01"}},
        {"metrics": ["a"], "time_range": {"start": "2026-02-01", "end": "2026-01-01"}},
        {"metrics": ["a"], "limit": 0},
        {"metrics": ["a"], "unknown": 1},
    ],
)
def test_invalid_intents(bad: dict[str, object]) -> None:
    with pytest.raises(ValidationError):
        QueryIntent.model_validate(bad)


@pytest.mark.parametrize(
    ("relative", "fiscal", "start", "end"),
    [
        ("today", 1, "2026-05-10", "2026-05-11"),
        ("yesterday", 1, "2026-05-09", "2026-05-10"),
        ("last_7_days", 1, "2026-05-04", "2026-05-11"),
        ("last_30_days", 1, "2026-04-11", "2026-05-11"),
        ("this_month", 1, "2026-05-01", "2026-06-01"),
        ("last_month", 1, "2026-04-01", "2026-05-01"),
        ("month_to_date", 1, "2026-05-01", "2026-05-11"),
        ("this_quarter", 1, "2026-04-01", "2026-07-01"),
        ("last_quarter", 1, "2026-01-01", "2026-04-01"),
        ("quarter_to_date", 1, "2026-04-01", "2026-05-11"),
        ("this_year", 1, "2026-01-01", "2027-01-01"),
        ("last_year", 1, "2025-01-01", "2026-01-01"),
        ("year_to_date", 1, "2026-01-01", "2026-05-11"),
        # Fiscal year starting in April: FY quarters are Apr-Jun, Jul-Sep, Oct-Dec, Jan-Mar.
        ("this_year", 4, "2026-04-01", "2027-04-01"),
        ("last_year", 4, "2025-04-01", "2026-04-01"),
        ("year_to_date", 4, "2026-04-01", "2026-05-11"),
        ("this_quarter", 4, "2026-04-01", "2026-07-01"),
        # Fiscal year starting in October: on 10 May we are in FY Q3 (Apr-Jun).
        ("this_year", 10, "2025-10-01", "2026-10-01"),
        ("this_quarter", 11, "2026-05-01", "2026-08-01"),
    ],
)
def test_relative_ranges(relative: str, fiscal: int, start: str, end: str) -> None:
    window = resolve(TimeRange(relative=relative), TODAY, fiscal)  # type: ignore[arg-type]
    assert window == (dt.date.fromisoformat(start), dt.date.fromisoformat(end))


def test_absolute_ranges_and_bad_fiscal_month() -> None:
    assert resolve(TimeRange(start=dt.date(2026, 1, 1)), TODAY)[0] == dt.date(2026, 1, 1)
    assert resolve(TimeRange(end=dt.date(2026, 1, 1)), TODAY)[1] == dt.date(2026, 1, 1)
    with pytest.raises(ValidationFailedError):
        resolve(TimeRange(relative="today"), TODAY, 13)
    assert period_start(dt.date(2026, 1, 15), 3, 2) == dt.date(2025, 11, 1)


# ----------------------------------------------------------------------------- model and joins


def _entity(name: str, pk: str, columns: dict[str, str], time: str | None = None) -> EntityDef:
    return EntityDef(
        name,
        uuid.uuid5(uuid.NAMESPACE_DNS, name),
        name,
        pk,
        time,
        f"ds_{name}_v1",
        uuid.uuid5(uuid.NAMESPACE_URL, name),
        columns,
    )


ORDERS = {
    "order_id": "text",
    "order_date": "date",
    "customer_id": "text",
    "store": "text",
    "revenue": "numeric",
    "qty": "bigint",
    "status": "text",
}


def model(fiscal: int = 1) -> SemanticModel:
    return SemanticModel(
        schema="wh_acme",
        entities={
            "orders": _entity("orders", "order_id", ORDERS, "order_date"),
            "customers": _entity(
                "customers",
                "customer_id",
                {"customer_id": "text", "segment": "text", "region_code": "text", "email": "text"},
            ),
            "regions": _entity("regions", "code", {"code": "text", "region": "text"}),
        },
        joins=(
            JoinDef("orders", "customers", "customer_id"),
            JoinDef("customers", "regions", "region_code"),
        ),
        dimensions={
            "status": DimensionDef("status", "orders", "status"),
            "store": DimensionDef("store", "orders", "store"),
            "segment": DimensionDef("segment", "customers", "segment"),
            "region": DimensionDef("region", "regions", "region"),
            "email": DimensionDef("email", "customers", "email", pii=True),
            "qty_dim": DimensionDef("qty_dim", "orders", "qty"),
        },
        metrics={
            "revenue": MetricDef(
                "revenue", "orders", uuid.UUID(int=1), 1, "simple", "SUM(revenue)"
            ),
            "orders": MetricDef(
                "orders",
                "orders",
                uuid.UUID(int=2),
                2,
                "simple",
                "COUNT(*)",
                "status <> 'cancelled'",
            ),
            "aov": MetricDef("aov", "orders", uuid.UUID(int=3), 1, "derived", "revenue / orders"),
            "customers": MetricDef(
                "customers", "customers", uuid.UUID(int=4), 1, "simple", "COUNT(*)"
            ),
            "loop_a": MetricDef("loop_a", "orders", uuid.UUID(int=5), 1, "derived", "loop_b + 1"),
            "loop_b": MetricDef("loop_b", "orders", uuid.UUID(int=6), 1, "derived", "loop_a + 1"),
            "mixed": MetricDef(
                "mixed", "orders", uuid.UUID(int=7), 1, "derived", "revenue / customers"
            ),
            "pct": MetricDef(
                "pct",
                "orders",
                uuid.UUID(int=8),
                1,
                "simple",
                "SUM(CASE WHEN status LIKE 'a%' THEN 1 END)",
            ),
        },
        fiscal_year_start_month=fiscal,
    )


def test_join_paths_and_ambiguity() -> None:
    joins = list(model().joins)
    paths = join_paths("orders", joins)
    assert [j.to_entity for j in paths["regions"]] == ["customers", "regions"]
    assert join_paths("regions", joins) == {"regions": []}  # joins only go "up" (many-to-one)
    diamond = [*joins, JoinDef("orders", "stores", "store"), JoinDef("stores", "regions", "rc")]
    with pytest.raises(ValidationFailedError, match="more than one way"):
        join_paths("orders", diamond)
    cycle = [*joins, JoinDef("regions", "orders", "x")]
    with pytest.raises(ValidationFailedError):
        join_paths("orders", cycle)


# ----------------------------------------------------------------------------- compiler


def run(
    intent: Mapping[str, object],
    *,
    fiscal: int = 1,
    can_see_pii: bool = True,
    max_rows: int = 1000,
) -> CompiledQuery:
    return compile_intent(
        model(fiscal),
        QueryIntent.model_validate(intent),
        today=TODAY,
        max_rows=max_rows,
        can_see_pii=can_see_pii,
    )


def test_compiler_snapshot() -> None:
    compiled = run(
        {
            "metrics": ["revenue", "aov"],
            "dimensions": ["region"],
            "filters": [{"dimension": "status", "op": "in", "value": ["shipped", "done"]}],
            "time_range": {"relative": "last_quarter"},
            "time_grain": "month",
            "order_by": [{"field": "revenue"}],
            "limit": 10,
        }
    )
    assert compiled.sql == "\n".join(
        [
            'SELECT date_trunc(\'month\', "t0"."order_date")::date AS "period", '
            '"t2"."region" AS "region", SUM("t0"."revenue") AS "revenue", '
            'CAST((SUM("t0"."revenue")) AS DECIMAL) / '
            'NULLIF((COUNT(*) FILTER(WHERE "t0"."status" <> \'cancelled\')), 0) AS "aov"',
            'FROM "wh_acme"."ds_orders_v1" AS "t0"',
            'LEFT JOIN "wh_acme"."ds_customers_v1" AS "t1" '
            'ON "t1"."customer_id" = "t0"."customer_id"',
            'LEFT JOIN "wh_acme"."ds_regions_v1" AS "t2" ON "t2"."code" = "t1"."region_code"',
            'WHERE "t0"."order_date" >= %(p1)s AND "t0"."order_date" < %(p2)s '
            'AND "t0"."status" = ANY(%(p3)s::text[])',
            "GROUP BY 1, 2",
            "ORDER BY 3 DESC NULLS LAST, 1 ASC NULLS LAST, 2 ASC NULLS LAST",
            "LIMIT 10",
        ]
    )
    assert compiled.params == {
        "p1": dt.date(2026, 1, 1),
        "p2": dt.date(2026, 4, 1),
        "p3": ["shipped", "done"],
    }
    # Evidence: both metric versions used (aov and the orders metric inside it), all 3 tables.
    assert set(compiled.metric_version_ids) == {
        uuid.UUID(int=1),
        uuid.UUID(int=2),
        uuid.UUID(int=3),
    }
    assert len(compiled.dataset_version_ids) == 3
    assert [c.name for c in compiled.columns] == ["period", "region", "revenue", "aov"]


def test_compiler_is_deterministic() -> None:
    intent = {
        "metrics": ["aov", "revenue"],
        "dimensions": ["segment", "status"],
        "time_grain": "quarter",
    }
    first, second = run(intent), run(dict(intent))
    assert (first.sql, first.sql_hash, first.params) == (second.sql, second.sql_hash, second.params)
    reordered = run({**intent, "metrics": ["revenue", "aov"]})
    assert reordered.sql_hash != first.sql_hash  # column order is part of the request


def test_values_are_parameters_never_sql_text() -> None:
    evil = "x' OR 1=1; DROP TABLE t; --"
    compiled = run(
        {"metrics": ["revenue"], "filters": [{"dimension": "status", "op": "eq", "value": evil}]}
    )
    assert evil not in compiled.sql
    assert compiled.params == {"p1": evil}
    assert '"t0"."status" = %(p1)s::text' in compiled.sql


def test_percent_in_metric_sql_is_escaped_for_the_driver() -> None:
    assert "LIKE 'a%%'" in run({"metrics": ["pct"]}).sql


@pytest.mark.parametrize(
    ("dimension", "op", "value", "fragment"),
    [
        ("status", "ne", "x", '"t0"."status" <> %(p1)s::text'),
        ("qty_dim", "gt", 3, '"t0"."qty" > %(p1)s::bigint'),
        ("qty_dim", "gte", 3, '"t0"."qty" >= %(p1)s::bigint'),
        ("qty_dim", "lt", 3, '"t0"."qty" < %(p1)s::bigint'),
        ("qty_dim", "lte", 3, '"t0"."qty" <= %(p1)s::bigint'),
        ("qty_dim", "not_in", [1, 2], 'NOT ("t0"."qty" = ANY(%(p1)s::bigint[]))'),
        ("qty_dim", "between", [1, 5], '"t0"."qty" BETWEEN %(p1)s::bigint AND %(p2)s::bigint'),
        ("qty_dim", "is_null", None, '"t0"."qty" IS NULL'),
        ("qty_dim", "is_not_null", None, '"t0"."qty" IS NOT NULL'),
        ("segment", "eq", "B2B", '"t1"."segment" = %(p1)s::text'),  # filter adds the join
    ],
)
def test_filter_operators(dimension: str, op: str, value: object, fragment: str) -> None:
    filters = [{"dimension": dimension, "op": op, "value": value}]
    assert fragment in run({"metrics": ["revenue"], "filters": filters}).sql


@pytest.mark.parametrize(
    ("grain", "fiscal", "fragment"),
    [
        ("day", 1, 'date_trunc(\'day\', "t0"."order_date")::date'),
        ("week", 1, 'date_trunc(\'week\', "t0"."order_date")::date'),
        ("quarter", 1, 'date_trunc(\'quarter\', "t0"."order_date")::date'),
        ("year", 1, 'date_trunc(\'year\', "t0"."order_date")::date'),
        (
            "year",
            4,
            "(date_trunc('year', \"t0\".\"order_date\" - interval '3 months') "
            "+ interval '3 months')::date",
        ),
        ("month", 4, 'date_trunc(\'month\', "t0"."order_date")::date'),  # months never shift
    ],
)
def test_time_grains(grain: str, fiscal: int, fragment: str) -> None:
    assert fragment in run({"metrics": ["revenue"], "time_grain": grain}, fiscal=fiscal).sql


def test_limits_and_default_order() -> None:
    assert run({"metrics": ["revenue"]}, max_rows=50).sql.endswith(
        "LIMIT 51"
    )  # +1 detects truncation
    capped = run({"metrics": ["revenue"]}, max_rows=50)
    assert capped.limit == 50  # rows returned; the extra fetched row only signals truncation
    over = run({"metrics": ["revenue"], "limit": 500}, max_rows=50)
    assert (over.limit, over.sql.endswith("LIMIT 51")) == (50, True)  # the cap decides
    own = run({"metrics": ["revenue"], "limit": 7}, max_rows=50)
    assert (own.limit, own.sql.endswith("LIMIT 7")) == (7, True)  # the user decides: no extra
    assert "ORDER BY" not in run({"metrics": ["revenue"]}).sql  # a single total row
    assert "ORDER BY 1 ASC NULLS LAST" in run({"metrics": ["revenue"], "dimensions": ["store"]}).sql


@pytest.mark.parametrize(
    ("intent", "message"),
    [
        ({"metrics": ["nope"]}, "Unknown metric"),
        ({"metrics": ["revenue"], "dimensions": ["nope"]}, "Unknown dimension"),
        ({"metrics": ["revenue", "customers"]}, "same entity"),
        ({"metrics": ["customers"], "dimensions": ["status"]}, "not reachable"),
        ({"metrics": ["customers"], "time_grain": "month"}, "no time column"),
        ({"metrics": ["loop_a"]}, "circular"),
        ({"metrics": ["mixed"]}, "mixes entities"),
        ({"metrics": ["revenue"], "order_by": [{"field": "segment"}]}, "Cannot order by"),
    ],
)
def test_rejections(intent: dict[str, object], message: str) -> None:
    with pytest.raises(QueryRejectedError, match=message):
        run(intent)


def test_pii_dimensions_are_masked_and_cannot_be_filtered() -> None:
    grouped = run({"metrics": ["revenue"], "dimensions": ["email"]}, can_see_pii=False)
    assert [c.masked for c in grouped.columns] == [True, False]
    assert not any(c.masked for c in run({"metrics": ["revenue"], "dimensions": ["email"]}).columns)
    with pytest.raises(QueryRejectedError, match="personal data"):
        run(
            {
                "metrics": ["revenue"],
                "filters": [{"dimension": "email", "op": "eq", "value": "a@b.c"}],
            },
            can_see_pii=False,
        )


def test_columns_missing_from_the_current_version_are_reported() -> None:
    broken = model()
    broken.metrics["gone"] = MetricDef(
        "gone", "orders", uuid.UUID(int=9), 1, "simple", "SUM(old_col)"
    )
    with pytest.raises(QueryRejectedError, match="no longer exists"):
        compile_intent(broken, QueryIntent(metrics=["gone"]), today=TODAY, max_rows=10)


def test_quote_doubles_embedded_quotes() -> None:
    assert quote('a"b') == '"a""b"'
