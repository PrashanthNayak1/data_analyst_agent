"""Validation rules (FR-DQ-04): typed configuration and SQL evaluation.

A rule is declared once per dataset and evaluated against every new version.
Configuration is validated *before* it is stored (unknown columns, wrong
column types, invalid regular expressions are rejected with a clear message),
so evaluation only meets problems caused by a later version's changed shape.

Evaluation turns each row-level rule into a ``WHERE`` condition that selects
the *violating* rows, then counts them and fetches a few samples
(``_row_id`` + ``_source_line``, so a person can find the row in the file).
Column names are quoted identifiers; values are query parameters, never
pasted into SQL text.
"""

from __future__ import annotations

import datetime as dt
import re
from dataclasses import dataclass
from typing import Annotated, Any, Literal

import psycopg
from psycopg import sql
from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    TypeAdapter,
    ValidationError,
    field_validator,
    model_validator,
)

from insight_engine.core.errors import ValidationFailedError
from insight_engine.domain.enums import QualityRuleType
from insight_engine.quality.profiling import NUMERIC_TYPES, TEMPORAL_TYPES

MAX_SAMPLES = 10


class _Config(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class NotNullConfig(_Config):
    rule_type: Literal["not_null"] = "not_null"
    column: str


class RangeConfig(_Config):
    rule_type: Literal["range"] = "range"
    column: str
    # Numbers for numeric columns, ISO dates/timestamps for temporal columns.
    min: float | str | None = None
    max: float | str | None = None

    # A model validator, not a field validator: pydantic skips field validators
    # for fields left at their default, so "neither bound given" would pass.
    @model_validator(mode="after")
    def _at_least_one_bound(self) -> RangeConfig:
        if self.min is None and self.max is None:
            raise ValueError("give min, max or both")
        return self


class AllowedValuesConfig(_Config):
    rule_type: Literal["allowed_values"] = "allowed_values"
    column: str
    values: Annotated[list[str], Field(min_length=1, max_length=1000)]


class RegexConfig(_Config):
    rule_type: Literal["regex"] = "regex"
    column: str
    pattern: Annotated[str, Field(min_length=1, max_length=500)]

    @field_validator("pattern")
    @classmethod
    def _compiles(cls, value: str) -> str:
        try:
            re.compile(value)
        except re.error as exc:
            raise ValueError(f"invalid regular expression: {exc}") from exc
        return value


class UniqueConfig(_Config):
    """Uniqueness of one column or a business key made of several columns."""

    rule_type: Literal["unique"] = "unique"
    columns: Annotated[list[str], Field(min_length=1, max_length=10)]


class FreshnessConfig(_Config):
    rule_type: Literal["freshness"] = "freshness"
    column: str
    max_age_days: Annotated[int, Field(ge=0, le=36_500)]


RuleConfig = Annotated[
    NotNullConfig
    | RangeConfig
    | AllowedValuesConfig
    | RegexConfig
    | UniqueConfig
    | FreshnessConfig,
    Field(discriminator="rule_type"),
]
_ADAPTER: TypeAdapter[RuleConfig] = TypeAdapter(RuleConfig)


def parse_config(rule_type: str, config: dict[str, Any]) -> RuleConfig:
    try:
        return _ADAPTER.validate_python({**config, "rule_type": rule_type})
    except ValidationError as exc:
        problems = "; ".join(
            f"{'.'.join(str(p) for p in e['loc'][1:]) or 'config'}: {e['msg']}"
            for e in exc.errors()
        )
        raise ValidationFailedError(f"Invalid {rule_type} rule - {problems}") from None


def referenced_columns(config: RuleConfig) -> list[str]:
    return list(config.columns) if isinstance(config, UniqueConfig) else [config.column]


def check_against_columns(config: RuleConfig, column_types: dict[str, str]) -> None:
    """Reject rules that cannot work on the dataset's current columns."""
    for name in referenced_columns(config):
        if name not in column_types:
            raise ValidationFailedError(f"Unknown column {name!r}.")
    if isinstance(config, RangeConfig):
        kind = column_types[config.column]
        if kind in NUMERIC_TYPES:
            for bound in (config.min, config.max):
                if bound is not None and not isinstance(bound, int | float):
                    raise ValidationFailedError("Range bounds must be numbers for this column.")
        elif kind in TEMPORAL_TYPES:
            for bound in (config.min, config.max):
                if bound is not None:
                    _parse_temporal(bound)
        else:
            raise ValidationFailedError("Range rules need a numeric, date or timestamp column.")
    if isinstance(config, FreshnessConfig) and column_types[config.column] not in TEMPORAL_TYPES:
        raise ValidationFailedError("Freshness rules need a date or timestamp column.")


def _parse_temporal(value: float | str) -> dt.datetime:
    try:
        return dt.datetime.fromisoformat(str(value))
    except ValueError:
        raise ValidationFailedError(
            f"{value!r} is not an ISO date or timestamp (e.g. 2026-01-31)."
        ) from None


# ----------------------------------------------------------------------------- evaluation


@dataclass(frozen=True)
class RuleOutcome:
    violation_count: int
    samples: list[dict[str, Any]]
    # Share of rows that pass, for the validity part of the quality score.
    pass_ratio: float
    detail: str


def evaluate(
    conn: psycopg.Connection, schema: str, table: str, config: RuleConfig, row_count: int
) -> RuleOutcome:
    target = sql.Identifier(schema, table)
    if isinstance(config, UniqueConfig):
        return _evaluate_unique(conn, target, config, row_count)
    if isinstance(config, FreshnessConfig):
        return _evaluate_freshness(conn, target, config)

    condition, params, description = _violation_condition(config)
    col = sql.Identifier(config.column)
    count_row = conn.execute(
        sql.SQL("SELECT count(*) FROM {t} WHERE {cond}").format(t=target, cond=condition), params
    ).fetchone()
    violations = int(count_row[0]) if count_row else 0
    rows = conn.execute(
        sql.SQL(
            "SELECT _row_id, _source_line, {c}::text FROM {t} WHERE {cond} "
            "ORDER BY _row_id LIMIT %s"
        ).format(c=col, t=target, cond=condition),
        (*params, MAX_SAMPLES),
    ).fetchall()
    return RuleOutcome(
        violation_count=violations,
        samples=[{"row_id": r, "source_line": line, "value": v} for r, line, v in rows],
        pass_ratio=1 - violations / row_count if row_count else 1.0,
        detail=description,
    )


def _violation_condition(config: RuleConfig) -> tuple[sql.Composable, tuple[Any, ...], str]:
    if isinstance(config, NotNullConfig):
        col = sql.Identifier(config.column)
        return sql.SQL("{c} IS NULL").format(c=col), (), "value is missing"
    if isinstance(config, RangeConfig):
        col = sql.Identifier(config.column)
        parts: list[sql.Composable] = []
        params: list[Any] = []
        if config.min is not None:
            parts.append(sql.SQL("{c} < %s").format(c=col))
            params.append(config.min)
        if config.max is not None:
            parts.append(sql.SQL("{c} > %s").format(c=col))
            params.append(config.max)
        return (
            sql.SQL("({})").format(sql.SQL(" OR ").join(parts)),
            tuple(params),
            f"outside [{config.min if config.min is not None else '-inf'}, "
            f"{config.max if config.max is not None else '+inf'}]",
        )
    if isinstance(config, AllowedValuesConfig):
        col = sql.Identifier(config.column)
        return (
            sql.SQL("{c} IS NOT NULL AND NOT ({c}::text = ANY(%s))").format(c=col),
            (list(config.values),),
            f"not one of {len(config.values)} allowed values",
        )
    if isinstance(config, RegexConfig):
        col = sql.Identifier(config.column)
        return (
            sql.SQL("{c} IS NOT NULL AND NOT ({c}::text ~ %s)").format(c=col),
            (config.pattern,),
            f"does not match /{config.pattern}/",
        )
    raise TypeError(f"not a row-level rule: {type(config).__name__}")  # pragma: no cover


def _evaluate_unique(
    conn: psycopg.Connection, target: sql.Identifier, config: UniqueConfig, row_count: int
) -> RuleOutcome:
    cols = sql.SQL(", ").join(sql.Identifier(c) for c in config.columns)
    # Rows whose key contains NULL are not compared (like a UNIQUE constraint).
    not_null = sql.SQL(" AND ").join(
        sql.SQL("{} IS NOT NULL").format(sql.Identifier(c)) for c in config.columns
    )
    count_row = conn.execute(
        sql.SQL(
            "SELECT coalesce(sum(n - 1), 0) FROM (SELECT count(*) AS n FROM {t} WHERE {nn} "
            "GROUP BY {cols} HAVING count(*) > 1) d"
        ).format(t=target, nn=not_null, cols=cols)
    ).fetchone()
    violations = int(count_row[0]) if count_row else 0
    rows = conn.execute(
        sql.SQL(
            "SELECT count(*) AS n, (array_agg(_row_id ORDER BY _row_id))[1:5], "
            "(array_agg(_source_line ORDER BY _row_id))[1:5], "
            "concat_ws(' | ', {text_cols}) FROM {t} WHERE {nn} GROUP BY {cols} "
            "HAVING count(*) > 1 ORDER BY n DESC, min(_row_id) LIMIT %s"
        ).format(
            text_cols=sql.SQL(", ").join(
                sql.SQL("{}::text").format(sql.Identifier(c)) for c in config.columns
            ),
            t=target,
            nn=not_null,
            cols=cols,
        ),
        (MAX_SAMPLES,),
    ).fetchall()
    return RuleOutcome(
        violation_count=violations,
        samples=[
            {"key": key, "occurrences": n, "row_ids": list(ids), "source_lines": list(lines)}
            for n, ids, lines, key in rows
        ],
        pass_ratio=1 - violations / row_count if row_count else 1.0,
        detail=f"duplicate values of ({', '.join(config.columns)})",
    )


def _evaluate_freshness(
    conn: psycopg.Connection, target: sql.Identifier, config: FreshnessConfig
) -> RuleOutcome:
    col = sql.Identifier(config.column)
    row = conn.execute(
        sql.SQL("SELECT max({c})::text, (current_date - max({c})::date) FROM {t}").format(
            c=col, t=target
        )
    ).fetchone()
    latest, age_days = row if row else (None, None)
    stale = latest is None or int(age_days) > config.max_age_days
    return RuleOutcome(
        violation_count=1 if stale else 0,
        samples=[{"latest": latest, "age_days": age_days}],
        pass_ratio=0.0 if stale else 1.0,
        detail=(
            "no values at all"
            if latest is None
            else f"latest value {latest} is {age_days} days old (limit {config.max_age_days})"
        ),
    )


__all__ = [
    "QualityRuleType",
    "RuleConfig",
    "RuleOutcome",
    "check_against_columns",
    "evaluate",
    "parse_config",
    "referenced_columns",
]
