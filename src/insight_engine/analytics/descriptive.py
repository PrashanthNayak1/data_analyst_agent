"""Descriptive statistics (FR-ANL-01) in plain Python.

The inputs are metric values from one query result, at most a few thousand
numbers, so the standard library is enough and there is no pandas at runtime.

Conventions, chosen to match what analysts expect from spreadsheets and pandas:

- missing values (``None``) are counted, then ignored;
- the standard deviation is the **sample** one (n - 1), undefined for n < 2;
- percentiles use linear interpolation between the closest ranks
  (pandas/numpy's default, Excel's ``PERCENTILE.INC``).
"""

from __future__ import annotations

import math
import statistics
from collections.abc import Iterable
from dataclasses import dataclass
from decimal import Decimal

Number = int | float | Decimal


@dataclass(frozen=True)
class Description:
    count: int  # non-missing values
    missing: int
    sum: float | None
    mean: float | None
    std: float | None  # sample standard deviation; None below two values
    min: float | None
    p25: float | None
    median: float | None
    p75: float | None
    max: float | None


def _finite(values: Iterable[Number | None]) -> tuple[list[float], int]:
    present: list[float] = []
    missing = 0
    for value in values:
        if value is None:
            missing += 1
            continue
        number = float(value)
        if not math.isfinite(number):
            raise ValueError("Values must be finite numbers.")
        present.append(number)
    return present, missing


def percentile(ordered: list[float], q: float) -> float:
    """Linear interpolation between closest ranks; ``ordered`` must be sorted and non-empty."""
    if not ordered:
        raise ValueError("percentile of no values")
    if not 0.0 <= q <= 1.0:
        raise ValueError("q must be between 0 and 1")
    position = (len(ordered) - 1) * q
    low = math.floor(position)
    high = min(low + 1, len(ordered) - 1)
    fraction = position - low
    return ordered[low] + (ordered[high] - ordered[low]) * fraction


def describe(values: Iterable[Number | None]) -> Description:
    present, missing = _finite(values)
    if not present:
        return Description(0, missing, None, None, None, None, None, None, None, None)
    ordered = sorted(present)
    return Description(
        count=len(present),
        missing=missing,
        sum=math.fsum(present),
        mean=statistics.fmean(present),
        std=statistics.stdev(present) if len(present) > 1 else None,
        min=ordered[0],
        p25=percentile(ordered, 0.25),
        median=percentile(ordered, 0.5),
        p75=percentile(ordered, 0.75),
        max=ordered[-1],
    )
