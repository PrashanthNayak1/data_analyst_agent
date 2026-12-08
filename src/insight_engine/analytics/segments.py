"""Segment comparison, ranking and Pareto analysis (FR-ANL-04).

Each function takes ``(label, value)`` pairs, one per group of a query result
(a region, a product...). Groups whose value is missing are counted and left
out, never treated as zero. Ordering is fully deterministic: equal values are
ordered by label, so the same data always gives the same answer.
"""

from __future__ import annotations

import math
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from decimal import Decimal
from typing import Any, Literal

from insight_engine.analytics.kpi import Change, change

Number = int | float | Decimal
Pair = tuple[Any, Number | None]
TOLERANCE = 1e-9  # cumulative shares are sums of floats


def _label_key(label: Any) -> tuple[bool, str]:
    return (label is None, str(label))


def _present(rows: Iterable[Pair]) -> tuple[list[tuple[Any, float]], int]:
    present: list[tuple[Any, float]] = []
    missing = 0
    for label, value in rows:
        if value is None:
            missing += 1
        else:
            number = float(value)
            if not math.isfinite(number):
                raise ValueError("Values must be finite numbers.")
            present.append((label, number))
    return present, missing


# ----------------------------------------------------------------------------- compare


@dataclass(frozen=True)
class SegmentComparison:
    label: Any
    value: float
    share: float | None  # of the total; None when the total is zero
    versus: Change  # against the baseline segment, or the average


@dataclass(frozen=True)
class Comparison:
    total: float
    average: float | None
    baseline: Any  # the baseline label, or None when comparing with the average
    segments: list[SegmentComparison]
    excluded_missing: int


def compare(rows: Sequence[Pair], baseline: Any = None) -> Comparison:
    """Each segment's share of the total and its difference from a baseline segment.

    Without a baseline, each segment is compared with the average segment.
    """
    present, missing = _present(rows)
    total = math.fsum(v for _, v in present)
    average = total / len(present) if present else None
    if baseline is not None:
        values = dict(present)
        if baseline not in values:
            raise ValueError(f"Baseline segment {baseline!r} has no value in the result.")
        reference: float | None = values[baseline]
    else:
        reference = average
    ordered = sorted(present, key=lambda p: (-p[1], _label_key(p[0])))
    return Comparison(
        total=total,
        average=average,
        baseline=baseline,
        segments=[
            SegmentComparison(
                label=label,
                value=value,
                share=value / total if total else None,
                versus=change(value, reference),
            )
            for label, value in ordered
        ],
        excluded_missing=missing,
    )


# ----------------------------------------------------------------------------- rank


@dataclass(frozen=True)
class RankedItem:
    rank: int  # competition ranking: equal values share a rank, the next is skipped (1, 2, 2, 4)
    label: Any
    value: float
    share: float | None
    tied: bool


@dataclass(frozen=True)
class Ranking:
    direction: Literal["top", "bottom"]
    items: list[RankedItem]
    considered: int
    excluded_missing: int
    total: float


def rank(rows: Sequence[Pair], n: int, direction: Literal["top", "bottom"] = "top") -> Ranking:
    if n < 1:
        raise ValueError("n must be at least 1.")
    present, missing = _present(rows)
    sign = -1 if direction == "top" else 1
    ordered = sorted(present, key=lambda p: (sign * p[1], _label_key(p[0])))
    total = math.fsum(v for _, v in present)
    counts: dict[float, int] = {}
    for _, value in present:
        counts[value] = counts.get(value, 0) + 1
    items: list[RankedItem] = []
    position_rank = 0
    for position, (label, value) in enumerate(ordered, start=1):
        if position == 1 or value != ordered[position - 2][1]:
            position_rank = position
        if position > n:
            break
        items.append(
            RankedItem(
                rank=position_rank,
                label=label,
                value=value,
                share=value / total if total else None,
                tied=counts[value] > 1,
            )
        )
    return Ranking(direction, items, len(present), missing, total)


# ----------------------------------------------------------------------------- pareto


@dataclass(frozen=True)
class ParetoItem:
    label: Any
    value: float
    share: float
    cumulative_share: float
    vital_few: bool


@dataclass(frozen=True)
class Pareto:
    threshold: float
    total: float
    items: list[ParetoItem]
    vital_few_count: int  # smallest number of segments reaching the threshold
    vital_few_item_share: float  # ... as a share of all segments ("20 % of products")
    vital_few_value_share: float  # ... and the share of the total they hold ("80 % of revenue")
    excluded_missing: int


def pareto(rows: Sequence[Pair], threshold: float = 0.8) -> Pareto:
    """Which few segments make up ``threshold`` of the total (the 80/20 rule)?

    Only defined for non-negative values with a positive total: with refunds
    netting against sales, "share of the total" stops meaning anything.
    """
    if not 0 < threshold <= 1:
        raise ValueError("threshold must be in (0, 1].")
    present, missing = _present(rows)
    if any(v < 0 for _, v in present):
        raise ValueError("Pareto analysis needs non-negative values.")
    total = math.fsum(v for _, v in present)
    if total <= 0:
        raise ValueError("Pareto analysis needs a positive total.")
    ordered = sorted(present, key=lambda p: (-p[1], _label_key(p[0])))
    items: list[ParetoItem] = []
    running, vital = 0.0, 0
    for label, value in ordered:
        before = running
        running = math.fsum((running, value / total))
        in_vital = before < threshold - TOLERANCE
        vital += in_vital
        items.append(ParetoItem(label, value, value / total, min(running, 1.0), in_vital))
    return Pareto(
        threshold=threshold,
        total=total,
        items=items,
        vital_few_count=vital,
        vital_few_item_share=vital / len(items),
        vital_few_value_share=items[vital - 1].cumulative_share,
        excluded_missing=missing,
    )
