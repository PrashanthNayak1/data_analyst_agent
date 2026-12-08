"""The semantic compiler: ``QueryIntent`` + ``SemanticModel`` -> one parameterised SELECT.

Guarantees, each enforced here and tested:

- **One statement, SELECT only.** The text is assembled from fixed keywords,
  quoted identifiers taken from the model, metric SQL re-rendered from
  allowlisted syntax trees (``semantic.expressions``) and placeholders.
- **Values are never in the SQL text.** Every filter value and date is a named
  parameter (``%(p1)s``), cast to the column's type.
- **No fan-out.** Joins are walked only from the metrics' entity along
  many-to-one joins (``semantic.model``), as LEFT JOINs, so every base row is
  counted exactly once whether or not the joined row exists.
- **Deterministic.** Aliases, parameter names, column order and ORDER BY
  tie-breakers depend only on the intent and the model, so the same intent and
  the same metric versions always produce byte-identical SQL (and hash).
- **Exact versions.** Queries read each dataset's *current version table*, not
  the friendly view, so the result can be tied to the versions it came from.
"""

from __future__ import annotations

import datetime as dt
import hashlib
from dataclasses import dataclass
from typing import Any

from sqlglot import exp

from insight_engine.core.errors import QueryRejectedError
from insight_engine.domain.enums import TimeGrain
from insight_engine.semantic import expressions
from insight_engine.semantic.intent import PERIOD, Filter, QueryIntent, resolve
from insight_engine.semantic.model import JoinDef, MetricDef, SemanticModel, path_to

BASE_ALIAS = "t0"
MAX_METRIC_DEPTH = 10
TEMPORAL = frozenset({"date", "timestamp", "timestamptz"})
CASTABLE = frozenset({"text", "bigint", "numeric", "boolean", "date", "timestamp", "timestamptz"})
_COMPARISON = {"eq": "=", "ne": "<>", "gt": ">", "gte": ">=", "lt": "<", "lte": "<="}


@dataclass(frozen=True)
class OutputColumn:
    name: str
    role: str  # dimension | period | metric
    masked: bool = False  # values replaced for users who may not see PII


@dataclass(frozen=True)
class CompiledQuery:
    sql: str
    params: dict[str, Any]
    sql_hash: str
    columns: tuple[OutputColumn, ...]
    entity: str
    dataset_version_ids: tuple[Any, ...]
    metric_version_ids: tuple[Any, ...]
    limit: int  # rows returned at most; the SQL fetches one more when the cap applies
    time_window: tuple[dt.date, dt.date] | None


def quote(name: str) -> str:
    return '"' + name.replace('"', '""') + '"'


class _Builder:
    """Collects aliases and parameters while one query is compiled."""

    def __init__(self, model: SemanticModel, base: str) -> None:
        self.model = model
        self.base = base
        self.aliases: dict[str, str] = {base: BASE_ALIAS}
        self.joins: list[tuple[str, JoinDef]] = []
        self.params: dict[str, Any] = {}

    def param(self, value: Any) -> str:
        name = f"p{len(self.params) + 1}"
        self.params[name] = value
        return f"%({name})s"

    def alias_for(self, entity: str) -> str:
        """Alias of an entity, adding the join path from the base entity if needed."""
        if entity in self.aliases:
            return self.aliases[entity]
        for join in path_to(self.model, self.base, entity):
            if join.to_entity not in self.aliases:
                self.aliases[join.to_entity] = f"t{len(self.aliases)}"
                self.joins.append((self.aliases[join.to_entity], join))
        return self.aliases[entity]

    def column(self, entity: str, column: str) -> str:
        if column not in self.model.entities[entity].column_types:
            raise QueryRejectedError(
                f"Column {column!r} no longer exists in {entity!r}; the semantic model "
                "needs updating for the dataset's current version."
            )
        return f"{quote(self.alias_for(entity))}.{quote(column)}"


def compile_intent(
    model: SemanticModel,
    intent: QueryIntent,
    *,
    today: dt.date,
    max_rows: int,
    can_see_pii: bool = True,
) -> CompiledQuery:
    metrics = [_metric(model, name) for name in intent.metrics]
    entities = {m.entity for m in metrics}
    if len(entities) != 1:
        raise QueryRejectedError(
            "All metrics in one query must belong to the same entity "
            f"(got {', '.join(sorted(entities))})."
        )
    base = entities.pop()
    entity = model.entities[base]
    if entity.table is None or entity.version_id is None:
        raise QueryRejectedError(f"Entity {base!r} has no loaded data yet.")
    b = _Builder(model, base)

    select: list[str] = []
    columns: list[OutputColumn] = []
    group: list[str] = []

    if intent.time_grain is not None:
        bucket = _time_bucket(b, base, intent.time_grain)
        select.append(f"{bucket} AS {quote(PERIOD)}")
        group.append(bucket)
        columns.append(OutputColumn(PERIOD, "period"))

    for name in intent.dimensions:
        dim = _dimension(model, name)
        if dim.pii and not can_see_pii and any(f.dimension == name for f in intent.filters):
            raise QueryRejectedError(f"You may not filter on {name!r}: it contains personal data.")
        ref = b.column(dim.entity, dim.column)
        select.append(f"{ref} AS {quote(name)}")
        group.append(ref)
        columns.append(OutputColumn(name, "dimension", masked=dim.pii and not can_see_pii))

    used_versions: dict[str, Any] = {}
    rendered: dict[str, exp.Expr] = {}
    for metric in metrics:
        tree = _render_metric(b, metric, rendered, used_versions, depth=0)
        # '%' is the placeholder marker for the driver: escape it inside metric SQL.
        select.append(f"{expressions.to_sql(tree).replace('%', '%%')} AS {quote(metric.name)}")
        columns.append(OutputColumn(metric.name, "metric"))

    where: list[str] = []
    window: tuple[dt.date, dt.date] | None = None
    if intent.time_range is not None:
        time_ref = _time_column(b, base)
        window = resolve(intent.time_range, today, model.fiscal_year_start_month)
        where.append(f"{time_ref} >= {b.param(window[0])}")
        where.append(f"{time_ref} < {b.param(window[1])}")
    for f in intent.filters:
        dim = _dimension(model, f.dimension)
        if dim.pii and not can_see_pii:
            raise QueryRejectedError(
                f"You may not filter on {f.dimension!r}: it contains personal data."
            )
        where.append(_condition(b, dim.entity, dim.column, f))

    order = _order_by(intent, columns)
    # ``limit`` is how many rows the caller gets. When the row cap (not the user's
    # own limit) decides it, fetch one row more: its presence means "truncated".
    if intent.limit is not None and intent.limit <= max_rows:
        limit, capped = intent.limit, False
    else:
        limit, capped = max_rows, True

    parts = [f"SELECT {', '.join(select)}"]
    parts.append(f"FROM {quote(model.schema)}.{quote(entity.table)} AS {quote(BASE_ALIAS)}")
    for alias, join in b.joins:
        target = model.entities[join.to_entity]
        if target.table is None or target.version_id is None:
            raise QueryRejectedError(f"Entity {join.to_entity!r} has no loaded data yet.")
        from_alias = b.aliases[join.from_entity]
        parts.append(
            f"LEFT JOIN {quote(model.schema)}.{quote(target.table)} AS {quote(alias)} "
            f"ON {quote(alias)}.{quote(target.primary_key)} = "
            f"{quote(from_alias)}.{quote(join.from_column)}"
        )
    if where:
        parts.append("WHERE " + " AND ".join(where))
    if group:
        parts.append("GROUP BY " + ", ".join(str(i) for i in range(1, len(group) + 1)))
    if order:
        parts.append("ORDER BY " + ", ".join(order))
    parts.append(f"LIMIT {int(limit) + 1 if capped else int(limit)}")
    sql = "\n".join(parts)

    involved = [base, *(join.to_entity for _, join in b.joins)]
    return CompiledQuery(
        sql=sql,
        params=b.params,
        sql_hash=hashlib.sha256(sql.encode()).hexdigest(),
        columns=tuple(columns),
        entity=base,
        dataset_version_ids=tuple(model.entities[e].version_id for e in involved),
        metric_version_ids=tuple(used_versions[k] for k in sorted(used_versions)),
        limit=limit,
        time_window=window,
    )


# ----------------------------------------------------------------------------- pieces


def _metric(model: SemanticModel, name: str) -> MetricDef:
    if name not in model.metrics:
        raise QueryRejectedError(f"Unknown metric {name!r}.")
    return model.metrics[name]


def _dimension(model: SemanticModel, name: str) -> Any:
    if name not in model.dimensions:
        raise QueryRejectedError(f"Unknown dimension {name!r}.")
    return model.dimensions[name]


def _render_metric(
    b: _Builder,
    metric: MetricDef,
    rendered: dict[str, exp.Expr],
    used_versions: dict[str, Any],
    depth: int,
) -> exp.Expr:
    if metric.name in rendered:
        return rendered[metric.name]
    if depth > MAX_METRIC_DEPTH:
        raise QueryRejectedError(f"Metric {metric.name!r} has a circular or too deep definition.")
    used_versions[metric.name] = metric.version_id
    if metric.kind == "simple":
        parsed = expressions.parse_simple(metric.expression)
        row_filter = expressions.parse_filter(metric.filter) if metric.filter else None

        def column_sql(name: str) -> exp.Expr:
            b.column(metric.entity, name)  # existence check
            return exp.column(name, table=b.alias_for(metric.entity), quoted=True)

        tree = expressions.render_simple(parsed, column_sql, row_filter)
    else:
        parsed = expressions.parse_derived(metric.expression)
        parts: dict[str, exp.Expr] = {}
        for name in sorted(parsed.columns):
            part = _metric(b.model, name)
            if part.entity != metric.entity:
                raise QueryRejectedError(
                    f"Derived metric {metric.name!r} mixes entities ({part.name!r} is on "
                    f"{part.entity!r}); its parts must share one entity."
                )
            parts[name] = _render_metric(b, part, rendered, used_versions, depth + 1)
        tree = expressions.render_derived(parsed, parts)
    rendered[metric.name] = tree
    return tree


def _time_column(b: _Builder, base: str) -> str:
    column = b.model.entities[base].time_column
    if column is None:
        raise QueryRejectedError(
            f"Entity {base!r} has no time column, so time filters and grains are unavailable."
        )
    if b.model.entities[base].column_types.get(column) not in TEMPORAL:
        raise QueryRejectedError(f"Time column {column!r} of {base!r} is not a date or timestamp.")
    return b.column(base, column)


def _time_bucket(b: _Builder, base: str, grain: TimeGrain) -> str:
    ref = _time_column(b, base)
    shift = b.model.fiscal_year_start_month - 1
    if grain in (TimeGrain.QUARTER, TimeGrain.YEAR) and shift:
        # Fiscal periods: move the date back by the shift, truncate, move forward again.
        return (
            f"(date_trunc('{grain.value}', {ref} - interval '{int(shift)} months') "
            f"+ interval '{int(shift)} months')::date"
        )
    return f"date_trunc('{grain.value}', {ref})::date"


def _condition(b: _Builder, entity: str, column: str, f: Filter) -> str:
    ref = b.column(entity, column)
    pg_type = b.model.entities[entity].column_types[column]
    if pg_type not in CASTABLE:  # pragma: no cover - ingestion only creates these types
        raise QueryRejectedError(f"Cannot filter on {column!r} of type {pg_type}.")
    cast = f"::{pg_type}"
    if f.op == "is_null":
        return f"{ref} IS NULL"
    if f.op == "is_not_null":
        return f"{ref} IS NOT NULL"
    if isinstance(f.value, list):  # in, not_in, between (checked by Filter)
        if f.op == "between":
            low, high = f.value
            return f"{ref} BETWEEN {b.param(low)}{cast} AND {b.param(high)}{cast}"
        test = f"{ref} = ANY({b.param(list(f.value))}{cast}[])"
        return test if f.op == "in" else f"NOT ({test})"
    return f"{ref} {_COMPARISON[f.op]} {b.param(f.value)}{cast}"


def _order_by(intent: QueryIntent, columns: list[OutputColumn]) -> list[str]:
    names = [c.name for c in columns]
    position = {name: i + 1 for i, name in enumerate(names)}
    order: list[str] = []
    seen: set[str] = set()
    for item in intent.order_by:
        if item.field not in position:
            raise QueryRejectedError(
                f"Cannot order by {item.field!r}: it is not a selected metric, dimension or period."
            )
        order.append(f"{position[item.field]} {item.direction.upper()} NULLS LAST")
        seen.add(item.field)
    # Tie-breakers on every grouping column: the row order is always fully determined.
    for c in columns:
        if c.role != "metric" and c.name not in seen:
            order.append(f"{position[c.name]} ASC NULLS LAST")
    return order
