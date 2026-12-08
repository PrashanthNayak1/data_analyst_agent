"""``QueryIntent``: what to compute, as typed data instead of SQL.

Phase 4's LLM will produce one of these (never SQL); for now tests and API
clients do. Everything is validated by pydantic before the compiler sees it:
names are plain identifiers, lists are bounded, operators come from a fixed
set, and filter values are data that will be sent as query *parameters*.

Time
----
``time_range`` is either absolute (``start`` inclusive, ``end`` exclusive) or
relative ("last_quarter", "year_to_date"...). Relative ranges are resolved
against an injected ``today`` so tests are deterministic, and quarters and
years follow the organisation's **fiscal year** (D-27): with a fiscal year
starting in April, "this_year" on 2026-05-10 is 2026-04-01 .. 2027-04-01.
"""

from __future__ import annotations

import datetime as dt
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

from insight_engine.core.errors import ValidationFailedError
from insight_engine.domain.enums import TimeGrain

Name = Annotated[str, Field(pattern=r"^[a-z][a-z0-9_]{0,62}$")]
Scalar = str | int | float | bool | dt.date
PERIOD = "period"  # the output column holding the time bucket

FilterOp = Literal[
    "eq", "ne", "gt", "gte", "lt", "lte", "in", "not_in", "between", "is_null", "is_not_null"
]
RelativeRange = Literal[
    "today",
    "yesterday",
    "last_7_days",
    "last_30_days",
    "this_month",
    "last_month",
    "this_quarter",
    "last_quarter",
    "this_year",
    "last_year",
    "year_to_date",
    "quarter_to_date",
    "month_to_date",
]


class _Frozen(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class Filter(_Frozen):
    dimension: Name
    op: FilterOp
    value: Scalar | list[Scalar] | None = None

    @model_validator(mode="after")
    def _value_matches_op(self) -> Filter:
        many = isinstance(self.value, list)
        if self.op in ("is_null", "is_not_null"):
            if self.value is not None:
                raise ValueError(f"{self.op} takes no value")
        elif self.op in ("in", "not_in"):
            if not many or not 1 <= len(self.value) <= 1000:  # type: ignore[arg-type]
                raise ValueError(f"{self.op} needs a list of 1-1000 values")
        elif self.op == "between":
            if not many or len(self.value) != 2:  # type: ignore[arg-type]
                raise ValueError("between needs [low, high]")
        elif self.value is None or many:
            raise ValueError(f"{self.op} needs a single value")
        return self


class TimeRange(_Frozen):
    start: dt.date | None = None
    end: dt.date | None = None  # exclusive
    relative: RelativeRange | None = None

    @model_validator(mode="after")
    def _one_kind(self) -> TimeRange:
        absolute = self.start is not None or self.end is not None
        if absolute == (self.relative is not None):
            raise ValueError("give either start/end or relative, not both or neither")
        if self.start and self.end and self.start >= self.end:
            raise ValueError("start must be before end")
        return self


class OrderBy(_Frozen):
    field: Name
    direction: Literal["asc", "desc"] = "desc"


class QueryIntent(_Frozen):
    metrics: Annotated[list[Name], Field(min_length=1, max_length=10)]
    dimensions: Annotated[list[Name], Field(max_length=5)] = []
    filters: Annotated[list[Filter], Field(max_length=20)] = []
    time_range: TimeRange | None = None
    time_grain: TimeGrain | None = None
    order_by: Annotated[list[OrderBy], Field(max_length=5)] = []
    limit: Annotated[int | None, Field(ge=1, le=100_000)] = None

    @model_validator(mode="after")
    def _no_duplicates(self) -> QueryIntent:
        for label, names in (("metrics", self.metrics), ("dimensions", self.dimensions)):
            if len(set(names)) != len(names):
                raise ValueError(f"{label} contain duplicates")
        if set(self.metrics) & set(self.dimensions):
            raise ValueError("a name cannot be both a metric and a dimension")
        return self


# ----------------------------------------------------------------------------- time

_PERIOD_MONTHS = {
    "this_month": 1,
    "last_month": 1,
    "month_to_date": 1,
    "this_quarter": 3,
    "last_quarter": 3,
    "quarter_to_date": 3,
    "this_year": 12,
    "last_year": 12,
    "year_to_date": 12,
}


def _add_months(day: dt.date, months: int) -> dt.date:
    index = day.year * 12 + (day.month - 1) + months
    return dt.date(index // 12, index % 12 + 1, 1)


def period_start(day: dt.date, months: int, fiscal_start: int) -> dt.date:
    """Start of the month/quarter/year (``months`` = 1/3/12) containing ``day``.

    Quarters and years are aligned to the fiscal year's first month.
    """
    offset = (day.month - fiscal_start) % months
    return _add_months(day.replace(day=1), -offset)


def resolve(
    time_range: TimeRange, today: dt.date, fiscal_start: int = 1
) -> tuple[dt.date, dt.date]:
    """Concrete ``[start, end)`` dates for a range. ``today`` is injected for determinism."""
    if not 1 <= fiscal_start <= 12:
        raise ValidationFailedError("fiscal_year_start_month must be 1-12.")
    if time_range.relative is None:
        start = time_range.start or dt.date(1, 1, 1)
        end = time_range.end or dt.date(9999, 12, 31)
        return start, end
    tomorrow = today + dt.timedelta(days=1)
    rel = time_range.relative
    if rel == "today":
        return today, tomorrow
    if rel == "yesterday":
        return today - dt.timedelta(days=1), today
    if rel in ("last_7_days", "last_30_days"):
        days = 7 if rel == "last_7_days" else 30
        return tomorrow - dt.timedelta(days=days), tomorrow  # includes today
    unit = _PERIOD_MONTHS[rel]
    current = period_start(today, unit, fiscal_start)
    if rel.startswith("this_"):
        return current, _add_months(current, unit)
    if rel.startswith("last_"):
        return _add_months(current, -unit), current
    return current, tomorrow  # *_to_date: from the period start up to and including today
