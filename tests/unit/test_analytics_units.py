"""Phase 3c analytics functions: hand-computed fixtures plus properties (hypothesis).

Exit criterion (docs/planning/phase-03-proposal.md section 4): KPI functions are
property-tested, with fixtures for zero base, missing periods and sign changes.
"""

from __future__ import annotations

import datetime as dt
import math
import statistics
from decimal import Decimal

import pytest
from hypothesis import given
from hypothesis import strategies as st

from insight_engine.analytics.descriptive import describe, percentile
from insight_engine.analytics.kpi import (
    ChangeStatus,
    add_months,
    change,
    kpi,
    last_complete_period,
    period_of,
    shift,
    year_ago,
)
from insight_engine.analytics.segments import compare, pareto, rank
from insight_engine.domain.enums import TimeGrain

D = dt.date
finite = st.floats(min_value=-1e9, max_value=1e9, allow_nan=False, allow_infinity=False)
positive = st.floats(min_value=0, max_value=1e9, allow_nan=False, allow_infinity=False)
grains = st.sampled_from(list(TimeGrain))
days = st.dates(min_value=D(1990, 1, 1), max_value=D(2100, 12, 31))


# ----------------------------------------------------------------------------- describe


def test_describe_by_hand() -> None:
    d = describe([1, 2, 3, 4, None, Decimal("10")])
    assert (d.count, d.missing, d.sum, d.min, d.max) == (5, 1, 20.0, 1.0, 10.0)
    assert d.mean == 4.0
    assert d.median == 3.0
    assert (d.p25, d.p75) == (2.0, 4.0)
    assert d.std == pytest.approx(statistics.stdev([1, 2, 3, 4, 10]))
    assert percentile([1.0, 2.0], 0.5) == 1.5  # interpolates between ranks


def test_describe_edge_cases() -> None:
    empty = describe([None, None])
    assert (empty.count, empty.missing, empty.mean, empty.std) == (0, 2, None, None)
    one = describe([7])
    assert (one.mean, one.std, one.p25, one.p75) == (7.0, None, 7.0, 7.0)
    with pytest.raises(ValueError, match="finite"):
        describe([1.0, math.inf])
    with pytest.raises(ValueError, match="no values"):
        percentile([], 0.5)
    with pytest.raises(ValueError, match="between 0 and 1"):
        percentile([1.0], 2)


@given(st.lists(finite, min_size=1, max_size=200))
def test_describe_properties(values: list[float]) -> None:
    d = describe(values)
    assert d.min is not None
    assert d.max is not None
    assert d.min <= d.p25 <= d.median <= d.p75 <= d.max  # type: ignore[operator]
    assert d.min - 1e-6 <= d.mean <= d.max + 1e-6  # type: ignore[operator]
    assert d.count == len(values)


# ----------------------------------------------------------------------------- change


@pytest.mark.parametrize(
    ("current", "previous", "absolute", "percent", "status"),
    [
        (120, 100, 20, 0.2, ChangeStatus.OK),
        (80, 100, -20, -0.2, ChangeStatus.OK),
        (0, 100, -100, -1.0, ChangeStatus.OK),  # a fall to zero is -100 %, not undefined
        (-50, -100, 50, 0.5, ChangeStatus.OK),  # a loss halved is an improvement
        (-150, -100, -50, -0.5, ChangeStatus.OK),
        (40, 0, 40, None, ChangeStatus.ZERO_BASE),
        (0, 0, 0, None, ChangeStatus.ZERO_BASE),
        (30, -20, 50, None, ChangeStatus.SIGN_CHANGE),
        (-30, 20, -50, None, ChangeStatus.SIGN_CHANGE),
        (None, 100, None, None, ChangeStatus.MISSING_CURRENT),
        (100, None, None, None, ChangeStatus.MISSING_PREVIOUS),
    ],
)
def test_change_by_hand(
    current: float | None,
    previous: float | None,
    absolute: float | None,
    percent: float | None,
    status: ChangeStatus,
) -> None:
    c = change(current, previous)
    assert (c.absolute, c.status) == (absolute, status)
    assert c.percent == (None if percent is None else pytest.approx(percent))


@given(finite, finite)
def test_change_properties(current: float, previous: float) -> None:
    c = change(current, previous)
    assert c.absolute == pytest.approx(current - previous)
    if c.percent is not None:
        assert c.status is ChangeStatus.OK
        assert previous != 0
        # The sign of the percentage always matches the direction of the move.
        assert math.copysign(1, c.percent) == math.copysign(1, current - previous) or (
            current == previous
        )
        assert c.percent * abs(previous) == pytest.approx(current - previous, rel=1e-9, abs=1e-6)
    else:
        assert c.status in (ChangeStatus.ZERO_BASE, ChangeStatus.SIGN_CHANGE)


@given(finite)
def test_no_change_is_zero_percent(value: float) -> None:
    c = change(value, value)
    assert c.absolute == 0
    assert c.percent in (0.0, None)  # None only for a zero base


# ----------------------------------------------------------------------------- periods


@pytest.mark.parametrize(
    ("day", "grain", "fiscal", "start"),
    [
        (D(2026, 6, 17), TimeGrain.DAY, 1, D(2026, 6, 17)),
        (D(2026, 6, 17), TimeGrain.WEEK, 1, D(2026, 6, 15)),  # Monday, like date_trunc
        (D(2026, 6, 17), TimeGrain.MONTH, 1, D(2026, 6, 1)),
        (D(2026, 6, 17), TimeGrain.QUARTER, 1, D(2026, 4, 1)),
        (D(2026, 6, 17), TimeGrain.YEAR, 1, D(2026, 1, 1)),
        (D(2026, 6, 17), TimeGrain.YEAR, 4, D(2026, 4, 1)),
        (D(2026, 2, 17), TimeGrain.YEAR, 4, D(2025, 4, 1)),
        (D(2026, 2, 17), TimeGrain.QUARTER, 2, D(2026, 2, 1)),
        (D(2026, 1, 17), TimeGrain.QUARTER, 2, D(2025, 11, 1)),
    ],
)
def test_period_of(day: dt.date, grain: TimeGrain, fiscal: int, start: dt.date) -> None:
    assert period_of(day, grain, fiscal) == start


def test_shifts_and_year_ago() -> None:
    assert shift(D(2026, 1, 1), TimeGrain.MONTH, -1) == D(2025, 12, 1)
    assert shift(D(2026, 1, 1), TimeGrain.QUARTER, -1) == D(2025, 10, 1)
    assert shift(D(2026, 6, 15), TimeGrain.WEEK, 1) == D(2026, 6, 22)
    assert year_ago(D(2028, 2, 29), TimeGrain.DAY) == D(2027, 2, 28)
    assert year_ago(D(2026, 6, 15), TimeGrain.WEEK) == D(2025, 6, 16)  # also a Monday
    assert year_ago(D(2026, 4, 1), TimeGrain.QUARTER) == D(2025, 4, 1)
    assert last_complete_period(D(2026, 6, 15), TimeGrain.MONTH) == D(2026, 5, 1)
    assert last_complete_period(D(2026, 6, 15), TimeGrain.YEAR, 4) == D(2025, 4, 1)
    assert add_months(D(2026, 12, 31), 1) == D(2027, 1, 1)


@given(days, grains, st.integers(min_value=1, max_value=12))
def test_period_properties(day: dt.date, grain: TimeGrain, fiscal: int) -> None:
    start = period_of(day, grain, fiscal)
    following = shift(start, grain, 1)
    assert start <= day < following  # the period contains the day
    assert period_of(start, grain, fiscal) == start  # starts are fixed points
    assert shift(following, grain, -1) == start
    assert period_of(year_ago(start, grain), grain, fiscal) == year_ago(start, grain)
    assert 359 <= (start - year_ago(start, grain)).days <= 366


# ----------------------------------------------------------------------------- KPI


def test_kpi_by_hand() -> None:
    series = {D(2025, 3, 1): 50, D(2026, 2, 1): 0, D(2026, 3, 1): 75}
    k = kpi(series, D(2026, 3, 1), TimeGrain.MONTH)
    assert (k.value, k.previous_period, k.year_ago_period) == (75.0, D(2026, 2, 1), D(2025, 3, 1))
    assert k.period_over_period.status is ChangeStatus.ZERO_BASE
    assert k.year_over_year.percent == pytest.approx(0.5)


def test_kpi_missing_periods_are_not_zero() -> None:
    k = kpi({D(2026, 3, 1): 75}, D(2026, 3, 1), TimeGrain.MONTH)
    assert k.period_over_period.status is ChangeStatus.MISSING_PREVIOUS
    assert k.year_over_year.status is ChangeStatus.MISSING_PREVIOUS
    gone = kpi({D(2026, 2, 1): 10}, D(2026, 3, 1), TimeGrain.MONTH)
    assert gone.value is None
    assert gone.period_over_period.status is ChangeStatus.MISSING_CURRENT


@given(st.dictionaries(days, finite, max_size=30), days, grains)
def test_kpi_properties(raw: dict[dt.date, float], day: dt.date, grain: TimeGrain) -> None:
    period = period_of(day, grain)
    series = {period_of(d, grain): v for d, v in raw.items()}
    k = kpi(series, period, grain)
    assert k.previous_period < k.period
    assert k.year_ago_period < k.period
    assert k.period_over_period == change(series.get(period), series.get(k.previous_period))


# ----------------------------------------------------------------------------- segments


ROWS = [("North", 50), ("South", 30), ("East", 20), ("West", None)]


def test_compare_by_hand() -> None:
    c = compare(ROWS)
    assert (c.total, c.excluded_missing) == (100.0, 1)
    assert c.average == pytest.approx(100 / 3)
    assert [s.label for s in c.segments] == ["North", "South", "East"]
    assert [s.share for s in c.segments] == [0.5, 0.3, 0.2]
    vs_south = compare(ROWS, baseline="South")
    north = vs_south.segments[0]
    assert north.versus.absolute == 20.0
    assert north.versus.percent == pytest.approx(2 / 3)
    with pytest.raises(ValueError, match="Baseline"):
        compare(ROWS, baseline="West")  # no value
    assert compare([("a", 0), ("b", 0)]).segments[0].share is None


def test_rank_by_hand() -> None:
    rows = [("a", 5), ("b", 9), ("c", 9), ("d", 1), ("e", None)]
    top = rank(rows, 3)
    assert [(i.rank, i.label, i.tied) for i in top.items] == [
        (1, "b", True),
        (1, "c", True),
        (3, "a", False),  # competition ranking: 1, 1, 3
    ]
    assert (top.considered, top.excluded_missing) == (4, 1)
    bottom = rank(rows, 2, "bottom")
    assert [(i.rank, i.label) for i in bottom.items] == [(1, "d"), (2, "a")]
    with pytest.raises(ValueError, match="at least 1"):
        rank(rows, 0)


def test_pareto_by_hand() -> None:
    rows = [("a", 60), ("b", 25), ("c", 10), ("d", 5)]
    p = pareto(rows)
    assert [i.cumulative_share for i in p.items] == pytest.approx([0.6, 0.85, 0.95, 1.0])
    assert [i.vital_few for i in p.items] == [True, True, False, False]
    assert (p.vital_few_count, p.vital_few_item_share) == (2, 0.5)
    assert p.vital_few_value_share == pytest.approx(0.85)
    exact = pareto([("a", 80), ("b", 20)])  # exactly 80 % with one item
    assert exact.vital_few_count == 1
    for bad, message in (
        ([("a", 5), ("b", -1)], "non-negative"),
        ([("a", 0)], "positive total"),
    ):
        with pytest.raises(ValueError, match=message):
            pareto(bad)
    with pytest.raises(ValueError, match="threshold"):
        pareto(rows, threshold=0)


labelled = st.lists(st.tuples(st.text(max_size=3), positive), min_size=1, max_size=40)


@given(labelled, st.floats(min_value=0.05, max_value=1.0))
def test_pareto_properties(rows: list[tuple[str, float]], threshold: float) -> None:
    if sum(v for _, v in rows) <= 0:
        return
    p = pareto(rows, threshold)
    shares = [i.cumulative_share for i in p.items]
    assert shares == sorted(shares)  # cumulative share never decreases
    assert shares[-1] == pytest.approx(1.0)
    assert p.vital_few_value_share >= threshold - 1e-6  # the vital few reach the threshold
    if p.vital_few_count > 1:  # ... and one fewer would not
        assert shares[p.vital_few_count - 2] < threshold + 1e-6


@given(labelled, st.integers(min_value=1, max_value=50))
def test_rank_properties(rows: list[tuple[str, float]], n: int) -> None:
    r = rank(rows, n)
    values = [i.value for i in r.items]
    assert values == sorted(values, reverse=True)
    assert len(r.items) == min(n, len(rows))
    assert all(i.rank <= p for p, i in enumerate(r.items, start=1))
    assert rank(rows, n).items == r.items  # deterministic
