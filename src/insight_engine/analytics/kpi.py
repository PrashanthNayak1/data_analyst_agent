"""KPI values with period-over-period and year-over-year change (FR-ANL-02).

A percentage change is only meaningful when the base is a positive or
negative number on the same side of zero as the new value. Instead of
returning a misleading number (or crashing on division by zero) every change
carries an explicit **status**:

==================  =====================================  ===================
status              example                                percent
==================  =====================================  ===================
``ok``              100 -> 120                             +20 %
``ok`` (negative)   -100 -> -50 (a loss halved)            +50 % (``/ |base|``)
``zero_base``       0 -> 40                                None (absolute: 40)
``sign_change``     -20 -> 30                              None (absolute: 50)
``missing_current`` no value for this period               None
``missing_previous`` no value for the comparison period    None
==================  =====================================  ===================

Periods follow the same rules as the compiler's time buckets: weeks start on
Monday (PostgreSQL ``date_trunc``), and quarters and years follow the
organisation's fiscal year (D-27), so the dates here match result rows exactly.
"""

from __future__ import annotations

import datetime as dt
from collections.abc import Mapping
from dataclasses import dataclass
from decimal import Decimal
from enum import StrEnum

from insight_engine.domain.enums import TimeGrain
from insight_engine.semantic.intent import period_start

Number = int | float | Decimal

_MONTHS = {TimeGrain.MONTH: 1, TimeGrain.QUARTER: 3, TimeGrain.YEAR: 12}


class ChangeStatus(StrEnum):
    OK = "ok"
    ZERO_BASE = "zero_base"
    SIGN_CHANGE = "sign_change"
    MISSING_CURRENT = "missing_current"
    MISSING_PREVIOUS = "missing_previous"


@dataclass(frozen=True)
class Change:
    current: float | None
    previous: float | None
    absolute: float | None  # current - previous
    percent: float | None  # as a fraction: 0.2 means +20 %
    status: ChangeStatus


def change(current: Number | None, previous: Number | None) -> Change:
    cur = None if current is None else float(current)
    prev = None if previous is None else float(previous)
    if cur is None:
        return Change(cur, prev, None, None, ChangeStatus.MISSING_CURRENT)
    if prev is None:
        return Change(cur, prev, None, None, ChangeStatus.MISSING_PREVIOUS)
    absolute = cur - prev
    if prev == 0:
        return Change(cur, prev, absolute, None, ChangeStatus.ZERO_BASE)
    if (prev < 0 < cur) or (cur < 0 < prev):
        return Change(cur, prev, absolute, None, ChangeStatus.SIGN_CHANGE)
    return Change(cur, prev, absolute, absolute / abs(prev), ChangeStatus.OK)


# ----------------------------------------------------------------------------- periods


def add_months(day: dt.date, months: int) -> dt.date:
    """First day of the month ``months`` away from ``day``'s month."""
    index = day.year * 12 + (day.month - 1) + months
    return dt.date(index // 12, index % 12 + 1, 1)


def period_of(day: dt.date, grain: TimeGrain, fiscal_start: int = 1) -> dt.date:
    """Start of the period containing ``day``: the value of the ``period`` column."""
    if grain is TimeGrain.DAY:
        return day
    if grain is TimeGrain.WEEK:
        return day - dt.timedelta(days=day.weekday())
    return period_start(day, _MONTHS[grain], fiscal_start)


def shift(start: dt.date, grain: TimeGrain, periods: int) -> dt.date:
    """The period start ``periods`` periods away (negative: earlier)."""
    if grain is TimeGrain.DAY:
        return start + dt.timedelta(days=periods)
    if grain is TimeGrain.WEEK:
        return start + dt.timedelta(weeks=periods)
    return add_months(start, _MONTHS[grain] * periods)


def year_ago(start: dt.date, grain: TimeGrain) -> dt.date:
    """The comparable period one year earlier.

    Weeks compare with the week 52 weeks earlier (same weekday alignment);
    29 February compares with 28 February.
    """
    if grain is TimeGrain.DAY:
        try:
            return start.replace(year=start.year - 1)
        except ValueError:  # 29 February
            return start.replace(year=start.year - 1, day=28)
    if grain is TimeGrain.WEEK:
        return start - dt.timedelta(weeks=52)
    return add_months(start, -12)


def last_complete_period(today: dt.date, grain: TimeGrain, fiscal_start: int = 1) -> dt.date:
    return shift(period_of(today, grain, fiscal_start), grain, -1)


# ----------------------------------------------------------------------------- KPI


@dataclass(frozen=True)
class Kpi:
    grain: TimeGrain
    period: dt.date
    value: float | None
    previous_period: dt.date
    year_ago_period: dt.date
    period_over_period: Change
    year_over_year: Change


def kpi(series: Mapping[dt.date, Number | None], period: dt.date, grain: TimeGrain) -> Kpi:
    """The KPI for ``period`` (a period start) compared with the previous period and a year ago.

    A period absent from ``series`` is *missing*, not zero: no orders in a
    month is a fact the query reports as a missing row, and treating it as 0
    would invent a -100 % change.
    """
    previous, earlier = shift(period, grain, -1), year_ago(period, grain)
    value = series.get(period)
    return Kpi(
        grain=grain,
        period=period,
        value=None if value is None else float(value),
        previous_period=previous,
        year_ago_period=earlier,
        period_over_period=change(value, series.get(previous)),
        year_over_year=change(value, series.get(earlier)),
    )
