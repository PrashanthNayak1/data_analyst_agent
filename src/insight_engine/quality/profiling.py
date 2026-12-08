"""Column profiling, missing-value analysis and duplicate detection - all in SQL.

Why in the database: a 1M-row table does not need to travel to Python to be
summarised. PostgreSQL scans it once per query and returns a few numbers.
Memory in the worker stays constant regardless of table size.

Statistics match pandas conventions so they can be checked against an
independent computation in tests (FR-DQ-01):

* ``stddev_samp`` = pandas ``std()`` (sample standard deviation, ddof=1);
* ``percentile_cont`` = pandas ``quantile()`` / ``median()`` (linear interpolation).

Outliers (FR-DQ-06), two common definitions:

* **IQR fences**: below Q1 - 1.5*IQR or above Q3 + 1.5*IQR (Tukey's rule);
* **robust z-score**: |0.6745 * (x - median) / MAD| > 3.5, where MAD is the
  median absolute deviation (Iglewicz & Hoaglin). Unlike the classic z-score,
  it is not distorted by the outliers it is trying to find.

All identifiers are quoted with ``psycopg.sql.Identifier``; all values are
passed as query parameters.
"""

from __future__ import annotations

import datetime as dt
from dataclasses import dataclass, field
from decimal import Decimal
from typing import Any

import psycopg
from psycopg import sql

NUMERIC_TYPES = frozenset({"bigint", "numeric"})
TEMPORAL_TYPES = frozenset({"date", "timestamp", "timestamptz"})
TOP_VALUES = 10
HISTOGRAM_BINS = 10
OUTLIER_SAMPLES = 5
DUPLICATE_SAMPLES = 5
IQR_FACTOR = 1.5
ROBUST_Z_THRESHOLD = 3.5
MAX_PERIODS = 400


@dataclass(frozen=True)
class ColumnSpec:
    name: str
    postgres_type: str


@dataclass
class ColumnStats:
    name: str
    row_count: int
    null_count: int
    distinct_count: int
    min_value: str | None = None
    max_value: str | None = None
    mean: float | None = None
    median: float | None = None
    stddev: float | None = None
    top_values: list[dict[str, Any]] = field(default_factory=list)
    histogram: list[dict[str, Any]] | None = None
    outliers: dict[str, Any] | None = None
    details: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class DuplicateResult:
    extra_rows: int  # rows that repeat an earlier row: what you would delete
    groups: int  # distinct values (or rows) that occur more than once
    samples: list[dict[str, Any]]


def _table(schema: str, table: str) -> sql.Composed:
    return sql.SQL("{}").format(sql.Identifier(schema, table))


def _text(value: object) -> str | None:
    if value is None:
        return None
    if isinstance(value, bool):  # SQL spelling, as in the database and the API
        return "true" if value else "false"
    if isinstance(value, dt.datetime | dt.date):
        return value.isoformat()
    if isinstance(value, Decimal):
        return format(value, "f")
    return str(value)


def _one(conn: psycopg.Connection, query: sql.Composed, params: Any = None) -> tuple[Any, ...]:
    row: tuple[Any, ...] | None = conn.execute(query, params).fetchone()
    if row is None:  # pragma: no cover - aggregates always return a row
        raise RuntimeError("aggregate query returned no row")
    return row


# ----------------------------------------------------------------------------- profiles


def profile_columns(
    conn: psycopg.Connection, schema: str, table: str, columns: list[ColumnSpec]
) -> list[ColumnStats]:
    target = _table(schema, table)
    # One scan for the counts of every column.
    parts: list[sql.Composable] = [sql.SQL("count(*)")]
    for column in columns:
        ident = sql.Identifier(column.name)
        parts.append(sql.SQL("count({c}), count(DISTINCT {c})").format(c=ident))
    counts = _one(conn, sql.SQL("SELECT {} FROM {}").format(sql.SQL(", ").join(parts), target))
    row_count = int(counts[0])

    results: list[ColumnStats] = []
    for index, column in enumerate(columns):
        non_null, distinct = int(counts[1 + 2 * index]), int(counts[2 + 2 * index])
        stats = ColumnStats(
            name=column.name,
            row_count=row_count,
            null_count=row_count - non_null,
            distinct_count=distinct,
        )
        if non_null:
            stats.top_values = _top_values(conn, target, column.name, non_null)
            if column.postgres_type in NUMERIC_TYPES:
                _numeric(conn, target, column.name, stats)
            elif column.postgres_type in TEMPORAL_TYPES:
                _temporal(conn, target, column.name, stats)
            elif column.postgres_type == "text":
                _text_lengths(conn, target, column.name, stats)
        results.append(stats)
    return results


def _top_values(
    conn: psycopg.Connection, target: sql.Composed, name: str, non_null: int
) -> list[dict[str, Any]]:
    col = sql.Identifier(name)
    rows = conn.execute(
        sql.SQL(
            "SELECT {c}, count(*) AS n FROM {t} WHERE {c} IS NOT NULL "
            "GROUP BY {c} ORDER BY n DESC, {c} LIMIT %s"
        ).format(c=col, t=target),
        (TOP_VALUES,),
    ).fetchall()
    return [
        {"value": _text(value), "count": int(n), "share": round(int(n) / non_null, 6)}
        for value, n in rows
    ]


def _numeric(conn: psycopg.Connection, target: sql.Composed, name: str, stats: ColumnStats) -> None:
    col = sql.Identifier(name)
    low, high, mean, stddev, quartiles = _one(
        conn,
        sql.SQL(
            "SELECT min({c}), max({c}), avg({c})::float8, stddev_samp({c})::float8, "
            "percentile_cont(ARRAY[0.25, 0.5, 0.75]) WITHIN GROUP (ORDER BY {c}) FROM {t}"
        ).format(c=col, t=target),
    )
    q1, median, q3 = (float(q) for q in quartiles)
    stats.min_value, stats.max_value = _text(low), _text(high)
    stats.mean, stats.median, stats.stddev = float(mean), median, stddev
    stats.details = {"q1": q1, "q3": q3}
    low_f, high_f = float(low), float(high)
    if low_f < high_f:
        stats.histogram = _numeric_histogram(conn, target, col, low_f, high_f)
    stats.outliers = _outliers(conn, target, col, q1, median, q3)


def _numeric_histogram(
    conn: psycopg.Connection, target: sql.Composed, col: sql.Identifier, low: float, high: float
) -> list[dict[str, Any]]:
    rows: dict[int, int] = dict(
        conn.execute(
            sql.SQL(
                # width_bucket puts the maximum into bucket N+1; least() folds it back.
                "SELECT least(width_bucket({c}::float8, %s, %s, %s), %s) AS b, count(*) "
                "FROM {t} WHERE {c} IS NOT NULL GROUP BY b"
            ).format(c=col, t=target),
            (low, high, HISTOGRAM_BINS, HISTOGRAM_BINS),
        ).fetchall()
    )
    width = (high - low) / HISTOGRAM_BINS
    return [
        {
            "lower": low + i * width,
            "upper": low + (i + 1) * width,
            "count": int(rows.get(i + 1, 0)),
        }
        for i in range(HISTOGRAM_BINS)
    ]


def _outliers(
    conn: psycopg.Connection,
    target: sql.Composed,
    col: sql.Identifier,
    q1: float,
    median: float,
    q3: float,
) -> dict[str, Any]:
    iqr = q3 - q1
    lower, upper = q1 - IQR_FACTOR * iqr, q3 + IQR_FACTOR * iqr
    (mad,) = _one(
        conn,
        sql.SQL(
            "SELECT percentile_cont(0.5) WITHIN GROUP (ORDER BY abs({c}::float8 - %s)) FROM {t}"
        ).format(c=col, t=target),
        (median,),
    )
    mad = float(mad or 0.0)
    # MAD = 0 means more than half the values are identical: the robust
    # z-score is undefined, so only the IQR rule is reported.
    robust_condition = (
        sql.SQL("abs(0.6745 * ({c}::float8 - %s) / %s) > %s").format(c=col)
        if mad > 0
        else sql.SQL("false")
    )
    robust_params: tuple[float, ...] = (median, mad, ROBUST_Z_THRESHOLD) if mad > 0 else ()
    iqr_count, robust_count = _one(
        conn,
        sql.SQL(
            "SELECT count(*) FILTER (WHERE {c} < %s OR {c} > %s), "
            "count(*) FILTER (WHERE {robust}) FROM {t}"
        ).format(c=col, robust=robust_condition, t=target),
        (lower, upper, *robust_params),
    )
    samples = conn.execute(
        sql.SQL(
            "SELECT _row_id, _source_line, {c} FROM {t} WHERE {c} < %s OR {c} > %s "
            "ORDER BY abs({c}::float8 - %s) DESC, _row_id LIMIT %s"
        ).format(c=col, t=target),
        (lower, upper, median, OUTLIER_SAMPLES),
    ).fetchall()
    return {
        "iqr": {"lower_fence": lower, "upper_fence": upper, "count": int(iqr_count)},
        "robust_z": {
            "threshold": ROBUST_Z_THRESHOLD,
            "mad": mad,
            "count": int(robust_count) if mad > 0 else None,
        },
        "samples": [
            {"row_id": int(r), "source_line": int(line), "value": _text(v)}
            for r, line, v in samples
        ],
    }


def _temporal(
    conn: psycopg.Connection, target: sql.Composed, name: str, stats: ColumnStats
) -> None:
    col = sql.Identifier(name)
    low, high, median = _one(
        conn,
        sql.SQL(
            "SELECT min({c}), max({c}), percentile_disc(0.5) WITHIN GROUP (ORDER BY {c}) FROM {t}"
        ).format(c=col, t=target),
    )
    stats.min_value, stats.max_value = _text(low), _text(high)
    stats.details = {"median": _text(median)}
    grain = period_grain(low, high)
    stats.details["histogram_grain"] = grain
    rows = conn.execute(
        sql.SQL(
            "SELECT date_trunc(%s, {c})::date AS p, count(*) FROM {t} "
            "WHERE {c} IS NOT NULL GROUP BY p ORDER BY p LIMIT %s"
        ).format(c=col, t=target),
        (grain, MAX_PERIODS),
    ).fetchall()
    stats.histogram = [{"period": p.isoformat(), "count": int(n)} for p, n in rows]


def _text_lengths(
    conn: psycopg.Connection, target: sql.Composed, name: str, stats: ColumnStats
) -> None:
    col = sql.Identifier(name)
    shortest, longest, average = _one(
        conn,
        sql.SQL(
            "SELECT min(length({c})), max(length({c})), avg(length({c}))::float8 FROM {t}"
        ).format(c=col, t=target),
    )
    stats.details = {
        "min_length": int(shortest),
        "max_length": int(longest),
        "avg_length": round(float(average), 3),
    }


def period_grain(low: object, high: object) -> str:
    """Pick day / month / year so a time histogram has a readable number of bars."""
    if not isinstance(low, dt.date) or not isinstance(high, dt.date):
        return "month"
    as_date = [v.date() if isinstance(v, dt.datetime) else v for v in (low, high)]
    span = (as_date[1] - as_date[0]).days
    if span <= 62:
        return "day"
    if span <= 3660:
        return "month"
    return "year"


# ----------------------------------------------------------------------------- missingness


def missing_by_period(
    conn: psycopg.Connection,
    schema: str,
    table: str,
    time_column: str,
    columns: list[str],
    grain: str,
) -> list[dict[str, Any]]:
    """Rows and NULL counts per column for each period of ``time_column`` (FR-DQ-02).

    Rows whose time value itself is NULL form their own period (``None``), so
    nothing disappears from the totals.
    """
    if grain not in ("day", "month", "year"):
        raise ValueError(f"unsupported grain {grain!r}")
    time_col = sql.Identifier(time_column)
    missing = [sql.SQL("count(*) - count({c})").format(c=sql.Identifier(name)) for name in columns]
    rows = conn.execute(
        sql.SQL(
            "SELECT date_trunc(%s, {t})::date AS p, count(*), {missing} FROM {tbl} "
            "GROUP BY p ORDER BY p NULLS LAST LIMIT %s"
        ).format(
            t=time_col,
            missing=sql.SQL(", ").join(missing) if missing else sql.SQL("0"),
            tbl=_table(schema, table),
        ),
        (grain, MAX_PERIODS),
    ).fetchall()
    result = []
    for row in rows:
        period, total, *counts = row
        result.append(
            {
                "period": period.isoformat() if period is not None else None,
                "rows": int(total),
                "missing": {
                    name: int(n) for name, n in zip(columns, counts, strict=False) if int(n)
                },
            }
        )
    return result


# ----------------------------------------------------------------------------- duplicates


def find_duplicates(
    conn: psycopg.Connection, schema: str, table: str, columns: list[str]
) -> DuplicateResult:
    """Rows sharing the same values in ``columns`` (all user columns = exact duplicates).

    ``GROUP BY`` treats NULLs as equal to each other, which is what people
    mean by "duplicate rows" (and what pandas ``duplicated()`` does).
    """
    if not columns:
        raise ValueError("at least one column is required")
    cols = sql.SQL(", ").join(sql.Identifier(c) for c in columns)
    target = _table(schema, table)
    extra, groups = _one(
        conn,
        sql.SQL(
            "SELECT coalesce(sum(n - 1), 0), count(*) FROM "
            "(SELECT count(*) AS n FROM {t} GROUP BY {cols} HAVING count(*) > 1) d"
        ).format(t=target, cols=cols),
    )
    samples = conn.execute(
        sql.SQL(
            "SELECT count(*) AS n, (array_agg(_row_id ORDER BY _row_id))[1:5], "
            "(array_agg(_source_line ORDER BY _row_id))[1:5] FROM {t} GROUP BY {cols} "
            "HAVING count(*) > 1 ORDER BY n DESC, min(_row_id) LIMIT %s"
        ).format(t=target, cols=cols),
        (DUPLICATE_SAMPLES,),
    ).fetchall()
    return DuplicateResult(
        extra_rows=int(extra),
        groups=int(groups),
        samples=[
            {"occurrences": int(n), "row_ids": list(ids), "source_lines": list(lines)}
            for n, ids, lines in samples
        ],
    )
