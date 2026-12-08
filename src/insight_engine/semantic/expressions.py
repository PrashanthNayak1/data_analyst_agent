"""The metric expression language: a small, allowlisted subset of SQL (D-23).

Stewards write metric definitions as SQL expressions, because analysts already
know them::

    sum(revenue) - sum(discount)
    count(distinct customer_id)
    sum(case when status = 'shipped' then revenue else 0 end)
    net_revenue / orders                      (a *derived* metric over other metrics)

Text is never pasted into a query. It is parsed with **sqlglot** into a syntax
tree, and every node of the tree must be on an **allowlist**: unknown
functions (``pg_sleep``), subqueries, table-qualified columns, casts to text,
comments and anything else simply fail validation. The compiler later
re-renders the *tree*, with columns rewritten to quoted, table-qualified
identifiers, so what runs is exactly what was validated.

Three kinds of expression:

- **simple**: at least one aggregate; every column sits inside an aggregate;
  aggregates are not nested.
- **derived**: arithmetic over other metrics' names and numbers; no aggregates.
- **filter**: a row condition (``status = 'shipped'``) with no aggregates; the
  compiler attaches it to every aggregate as ``FILTER (WHERE ...)``.

Two safety rewrites happen at compile time, so authors don't have to remember:
every divisor becomes ``NULLIF(divisor, 0)`` (no division-by-zero errors), and
every dividend is cast to ``NUMERIC`` (``count(*) / count(*)`` is not integer
division).
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Callable, Mapping
from dataclasses import dataclass

import sqlglot
from sqlglot import exp
from sqlglot.errors import ParseError

from insight_engine.core.errors import ValidationFailedError

DIALECT = "postgres"
MAX_EXPRESSION_LENGTH = 2000
MAX_NODES = 200

AGGREGATES: tuple[type[exp.Expr], ...] = (exp.Sum, exp.Count, exp.Avg, exp.Min, exp.Max)
_ARITHMETIC: tuple[type[exp.Expr], ...] = (
    exp.Add,
    exp.Sub,
    exp.Mul,
    exp.Div,
    exp.Mod,
    exp.Neg,
    exp.Paren,
)
_CONDITIONAL: tuple[type[exp.Expr], ...] = (exp.Case, exp.If, exp.Coalesce, exp.Nullif)
_PREDICATES: tuple[type[exp.Expr], ...] = (
    exp.EQ,
    exp.NEQ,
    exp.GT,
    exp.GTE,
    exp.LT,
    exp.LTE,
    exp.And,
    exp.Or,
    exp.Not,
    exp.Is,
    exp.In,
    exp.Between,
    exp.Like,
    exp.ILike,
)
_VALUES: tuple[type[exp.Expr], ...] = (
    exp.Column,
    exp.Identifier,
    exp.Literal,
    exp.Null,
    exp.Boolean,
)
_FUNCTIONS: tuple[type[exp.Expr], ...] = (exp.Abs, exp.Round)
_NUMERIC_CASTS = frozenset(
    {
        exp.DataType.Type.DECIMAL,
        exp.DataType.Type.DOUBLE,
        exp.DataType.Type.BIGINT,
        exp.DataType.Type.INT,
    }
)
ALLOWED: tuple[type[exp.Expr], ...] = (
    *AGGREGATES,
    *_ARITHMETIC,
    *_CONDITIONAL,
    *_PREDICATES,
    *_VALUES,
    *_FUNCTIONS,
    exp.Cast,
    exp.DataType,
    exp.Distinct,
    exp.Star,
)


@dataclass(frozen=True)
class ParsedExpression:
    tree: exp.Expr
    columns: frozenset[str]  # unqualified names referenced (columns, or metrics if derived)

    @property
    def canonical(self) -> str:
        """Normalised SQL text: same meaning, same text (whitespace, case, quoting)."""
        return self.tree.sql(dialect=DIALECT)


def _fail(what: str, problem: str) -> ValidationFailedError:
    return ValidationFailedError(f"Invalid {what}: {problem}")


def parse(text: str, what: str = "expression") -> ParsedExpression:
    """Parse and allowlist-check an expression. Raises ValidationFailedError."""
    source = text.strip()
    if not source:
        raise _fail(what, "it is empty")
    if len(source) > MAX_EXPRESSION_LENGTH:
        raise _fail(what, f"it is longer than {MAX_EXPRESSION_LENGTH} characters")
    if "--" in source or "/*" in source or ";" in source:
        raise _fail(what, "comments and ';' are not allowed")
    try:
        tree = sqlglot.parse_one(source, dialect=DIALECT)
    except ParseError as exc:
        first = exc.errors[0]["description"] if exc.errors else "syntax error"
        raise _fail(what, f"cannot be parsed ({first})") from None
    nodes = list(tree.walk())
    if len(nodes) > MAX_NODES:
        raise _fail(what, f"it has more than {MAX_NODES} parts")
    columns: set[str] = set()
    for node in nodes:
        if not isinstance(node, ALLOWED):
            raise _fail(what, f"{_describe(node)} is not allowed")
        if isinstance(node, exp.Column):
            if node.table or not isinstance(node.this, exp.Identifier):
                raise _fail(what, f"use plain column names, not {node.sql(dialect=DIALECT)!r}")
            columns.add(node.name)
        if isinstance(node, exp.Cast) and node.to.this not in _NUMERIC_CASTS:
            raise _fail(what, "only casts to numeric types are allowed")
        if isinstance(node, exp.Distinct) and not isinstance(node.parent, exp.Count):
            raise _fail(what, "DISTINCT is only allowed as count(distinct column)")
        if isinstance(node, exp.Star) and not isinstance(node.parent, exp.Count):
            raise _fail(what, "* is only allowed as count(*)")
        if isinstance(node, exp.In) and node.args.get("query") is not None:
            raise _fail(what, "IN needs a list of values")
    return ParsedExpression(tree, frozenset(columns))


def _describe(node: exp.Expr) -> str:
    if isinstance(node, exp.Anonymous):
        return f"function {node.name}()"
    if isinstance(node, exp.Func):
        return f"function {node.sql_name()}()"
    return type(node).__name__


def _aggregate_ancestor(node: exp.Expr) -> exp.Expr | None:
    parent = node.parent
    while parent is not None:
        if isinstance(parent, AGGREGATES):
            return parent
        parent = parent.parent
    return None


def parse_simple(text: str) -> ParsedExpression:
    parsed = parse(text, "metric expression")
    aggregates = list(parsed.tree.find_all(*AGGREGATES))
    if not aggregates:
        raise _fail("metric expression", "it needs an aggregate such as sum(), count() or avg()")
    for agg in aggregates:
        if _aggregate_ancestor(agg) is not None:
            raise _fail("metric expression", "aggregates cannot be nested")
    for column in parsed.tree.find_all(exp.Column):
        if _aggregate_ancestor(column) is None:
            raise _fail(
                "metric expression",
                f"column {column.name!r} must be inside an aggregate (e.g. sum({column.name}))",
            )
    return parsed


def parse_derived(text: str) -> ParsedExpression:
    parsed = parse(text, "derived metric")
    bad = parsed.tree.find(*AGGREGATES, exp.Case, exp.Cast, *_PREDICATES)
    if bad is not None:
        raise _fail("derived metric", "use only other metrics' names, numbers and + - * / ( ) here")
    if not parsed.columns:
        raise _fail("derived metric", "it must reference at least one other metric")
    return parsed


def parse_filter(text: str) -> ParsedExpression:
    parsed = parse(text, "metric filter")
    if parsed.tree.find(*AGGREGATES) is not None:
        raise _fail("metric filter", "aggregates are not allowed in a row filter")
    if not isinstance(parsed.tree, _PREDICATES):
        raise _fail("metric filter", "it must be a condition such as status = 'shipped'")
    return parsed


def definition_hash(kind: str, expression: str, filter_text: str | None) -> str:
    """Hash of the canonical definition: equal hashes mean equal compiled SQL."""
    payload = json.dumps(
        {"kind": kind, "expression": expression, "filter": filter_text},
        sort_keys=True,
        separators=(",", ":"),
    )
    return hashlib.sha256(payload.encode()).hexdigest()


# ----------------------------------------------------------------------------- rendering


def render_simple(
    parsed: ParsedExpression,
    column_sql: Callable[[str], exp.Expr],
    row_filter: ParsedExpression | None = None,
) -> exp.Expr:
    """A copy of a simple metric with qualified columns, its filter and the safety rewrites."""
    tree = _qualify(parsed.tree, column_sql)
    if row_filter is not None:
        condition = _qualify(row_filter.tree, column_sql)

        def attach(node: exp.Expr) -> exp.Expr:
            if isinstance(node, AGGREGATES):
                return exp.Filter(this=node.copy(), expression=exp.Where(this=condition.copy()))
            return node

        # transform() returns the new root: replace() on a root node would be a no-op.
        tree = tree.transform(attach)
    return _safe_division(tree)


def render_derived(parsed: ParsedExpression, metric_sql: Mapping[str, exp.Expr]) -> exp.Expr:
    """Substitute each referenced metric's (already rendered) SQL, in parentheses."""

    def substitute(node: exp.Expr) -> exp.Expr:
        if isinstance(node, exp.Column):
            return exp.Paren(this=metric_sql[node.name].copy())
        return node

    return _safe_division(parsed.tree.copy().transform(substitute))


def _qualify(tree: exp.Expr, column_sql: Callable[[str], exp.Expr]) -> exp.Expr:
    def rewrite(node: exp.Expr) -> exp.Expr:
        if isinstance(node, exp.Column):
            return column_sql(node.name)
        return node

    return tree.copy().transform(rewrite)


def _safe_division(tree: exp.Expr) -> exp.Expr:
    def rewrite(node: exp.Expr) -> exp.Expr:
        if isinstance(node, exp.Div) and not isinstance(node.this, exp.Cast):
            return exp.Div(
                this=exp.Cast(this=node.this, to=exp.DataType.build("numeric")),
                expression=exp.Nullif(this=node.expression, expression=exp.Literal.number(0)),
            )
        return node

    def unsafe(t: exp.Expr) -> bool:
        return any(not isinstance(d.this, exp.Cast) for d in t.find_all(exp.Div))

    # transform() does not descend into a node it has just replaced, so nested
    # divisions need another pass; each pass fixes at least one.
    for _ in range(MAX_NODES):
        if not unsafe(tree):
            break
        tree = tree.transform(rewrite)
    return tree


def to_sql(tree: exp.Expr) -> str:
    return tree.sql(dialect=DIALECT)
