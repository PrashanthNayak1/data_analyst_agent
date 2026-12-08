"""Column type detection over *every* value of a column.

How it works
------------
1. A ``ColumnTypeDetector`` sees each value of one column once (streaming,
   constant memory). For each candidate type it counts how many values do
   *not* fit. Candidates are tested from cheapest to most expensive and a
   candidate is dropped once it clearly cannot win.
2. ``result()`` picks the most specific type that fits **all** non-null
   values. A type that fits almost all values (>= 95 %) is reported as a
   *near miss* with sample offenders - usually a data quality problem
   ("one row says 'N/A ' in the revenue column").
3. ``converter_for()`` returns a function that turns a raw string into the
   canonical text PostgreSQL's COPY understands (``"1,234"`` -> ``"1234"``,
   ``"31/01/2026"`` -> ``"2026-01-31"``).

Design decisions
----------------
* Integers with leading zeros (``"00501"``) are **identifiers** (ZIP codes,
  product codes), not numbers: converting them would destroy information.
* ``0``/``1`` are integers, not booleans; booleans need words (true/yes/...).
* Day/month order is decided from evidence (a first part > 12 proves day-first).
  If no value can tell them apart, the column is loaded day-first and flagged
  ``ambiguous_date_order`` so a person can confirm it.
"""

from __future__ import annotations

import datetime as dt
import re
from collections.abc import Callable
from dataclasses import dataclass, field
from enum import StrEnum

NULL_TOKENS = frozenset(
    {"", "na", "n/a", "#n/a", "null", "none", "nan", "-", "--", "nil", "missing", "(blank)"}
)
TRUE_TOKENS = frozenset({"true", "yes", "y", "t"})
FALSE_TOKENS = frozenset({"false", "no", "n", "f"})
BIGINT_MAX = 2**63 - 1
NEAR_MISS_RATIO = 0.95
MAX_SAMPLES = 5

_INT = re.compile(r"^[+-]?(\d{1,3}(,\d{3})+|\d+)$")
_DEC = re.compile(r"^[+-]?((\d{1,3}(,\d{3})+|\d+)?\.\d+|(\d{1,3}(,\d{3})+|\d+)\.?)([eE][+-]?\d+)?$")
_CURRENCY = re.compile(
    r"^(?P<neg1>-)?\(?(?P<neg2>-)?\s*"
    r"(?:(?P<pre>[$€£¥₹]|USD|EUR|GBP|INR|JPY)\s?)?"
    r"(?P<num>(\d{1,3}(,\d{3})+|\d+)(\.\d+)?)"
    # The closing parenthesis of an accounting negative may come before or
    # after a trailing code: "(1,000.00 USD)" and "(1,000.00) USD".
    r"\s?\)?\s?(?P<post>[$€£¥₹]|USD|EUR|GBP|INR|JPY)?\s*\)?$"
)
_ISO_DATE = re.compile(r"^(\d{4})[-/](\d{1,2})[-/](\d{1,2})$")
_DMY_OR_MDY = re.compile(r"^(\d{1,2})[/.-](\d{1,2})[/.-](\d{4})$")
_ISO_DATETIME = re.compile(
    r"^(\d{4})-(\d{2})-(\d{2})[T ](\d{2}):(\d{2})(?::(\d{2})(\.\d{1,6})?)?"
    r"(?P<tz>Z|[+-]\d{2}:?\d{2})?$"
)


class PhysicalType(StrEnum):
    BOOLEAN = "boolean"
    INTEGER = "integer"
    DECIMAL = "decimal"
    CURRENCY = "currency"
    DATE = "date"
    DATETIME = "datetime"
    TEXT = "text"


POSTGRES_TYPES: dict[PhysicalType, str] = {
    PhysicalType.BOOLEAN: "boolean",
    PhysicalType.INTEGER: "bigint",
    PhysicalType.DECIMAL: "numeric",
    PhysicalType.CURRENCY: "numeric",
    PhysicalType.DATE: "date",
    PhysicalType.DATETIME: "timestamp",
    PhysicalType.TEXT: "text",
}

# Most specific first: the first candidate that fits every value wins.
_PRECEDENCE = (
    PhysicalType.BOOLEAN,
    PhysicalType.INTEGER,
    PhysicalType.DECIMAL,
    PhysicalType.CURRENCY,
    PhysicalType.DATE,
    PhysicalType.DATETIME,
)


def is_null(value: str) -> bool:
    return value.strip().lower() in NULL_TOKENS


def _valid_date(year: int, month: int, day: int) -> bool:
    try:
        dt.date(year, month, day)
    except ValueError:
        return False
    return True


@dataclass
class TypeResult:
    physical_type: PhysicalType
    postgres_type: str
    non_null_count: int
    null_count: int
    semantic_type: str | None = None
    date_order: str | None = None  # "ymd" | "dmy" | "mdy"
    currency_symbols: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    near_misses: list[dict[str, object]] = field(default_factory=list)

    def as_dict(self) -> dict[str, object]:
        return {
            "physical_type": self.physical_type.value,
            "postgres_type": self.postgres_type,
            "semantic_type": self.semantic_type,
            "non_null_count": self.non_null_count,
            "null_count": self.null_count,
            "date_order": self.date_order,
            "currency_symbols": self.currency_symbols,
            "warnings": self.warnings,
            "near_misses": self.near_misses,
        }


class ColumnTypeDetector:
    def __init__(self) -> None:
        self.non_null = 0
        self.nulls = 0
        self._misses: dict[PhysicalType, int] = dict.fromkeys(_PRECEDENCE, 0)
        self._samples: dict[PhysicalType, list[str]] = {t: [] for t in _PRECEDENCE}
        self._alive: set[PhysicalType] = set(_PRECEDENCE)
        self._leading_zero = False
        self._too_big = False
        self._symbols: set[str] = set()
        self._dmy_ok = True  # every slash-date valid as day/month/year
        self._mdy_ok = True
        self._slash_dates = 0
        self._tz_values = 0

    # ------------------------------------------------------------------ observe
    def observe(self, raw: str) -> None:
        value = raw.strip()
        if value.lower() in NULL_TOKENS:
            self.nulls += 1
            return
        self.non_null += 1
        for candidate in tuple(self._alive):
            if not self._fits(candidate, value):
                self._misses[candidate] += 1
                if len(self._samples[candidate]) < MAX_SAMPLES:
                    self._samples[candidate].append(raw)
                # Stop testing a candidate once it can no longer be a near miss.
                limit = max(20, (1 - NEAR_MISS_RATIO) * self.non_null)
                if self._misses[candidate] > limit:
                    self._alive.discard(candidate)

    def _fits(self, candidate: PhysicalType, value: str) -> bool:
        if candidate is PhysicalType.BOOLEAN:
            lowered = value.lower()
            return lowered in TRUE_TOKENS or lowered in FALSE_TOKENS
        if candidate is PhysicalType.INTEGER:
            if not _INT.match(value):
                return False
            digits = value.lstrip("+-").replace(",", "")
            if len(digits) > 1 and digits[0] == "0":
                self._leading_zero = True
            if int(digits) > BIGINT_MAX:
                self._too_big = True
            return True
        if candidate is PhysicalType.DECIMAL:
            return bool(_INT.match(value) or _DEC.match(value))
        if candidate is PhysicalType.CURRENCY:
            match = _CURRENCY.match(value)
            if not match or value.count("(") != value.count(")"):
                return False
            symbol = match.group("pre") or match.group("post")
            if symbol:
                self._symbols.add(symbol)
            return True
        if candidate is PhysicalType.DATE:
            return self._fits_date(value)
        if candidate is PhysicalType.DATETIME:
            match = _ISO_DATETIME.match(value)
            if match:
                year, month, day = (int(match.group(i)) for i in (1, 2, 3))
                if match.group("tz"):
                    self._tz_values += 1
                return _valid_date(year, month, day) and int(match.group(4)) < 24
            return self._fits_date(value)
        return True  # pragma: no cover

    def _fits_date(self, value: str) -> bool:
        iso = _ISO_DATE.match(value)
        if iso:
            return _valid_date(int(iso.group(1)), int(iso.group(2)), int(iso.group(3)))
        slash = _DMY_OR_MDY.match(value)
        if not slash:
            return False
        first, second, year = int(slash.group(1)), int(slash.group(2)), int(slash.group(3))
        dmy, mdy = _valid_date(year, second, first), _valid_date(year, first, second)
        if not (dmy or mdy):
            return False
        self._slash_dates += 1
        self._dmy_ok &= dmy
        self._mdy_ok &= mdy
        return self._dmy_ok or self._mdy_ok

    # ------------------------------------------------------------------- result
    def result(self) -> TypeResult:
        if self.non_null == 0:
            return self._text(semantic="empty")

        for candidate in _PRECEDENCE:
            if self._misses[candidate] == 0 and candidate in self._alive:
                if candidate is PhysicalType.INTEGER and self._leading_zero:
                    return self._text(
                        semantic="identifier",
                        warning="leading zeros: kept as text (codes such as ZIP or SKU)",
                    )
                if candidate is PhysicalType.INTEGER and self._too_big:
                    continue  # falls through to DECIMAL (numeric)
                if candidate is PhysicalType.CURRENCY and not self._symbols:
                    continue  # plain numbers were already DECIMAL
                if candidate is PhysicalType.DATETIME and 0 < self._tz_values < self.non_null:
                    return self._text(warning="mixes timestamps with and without time zone")
                return self._typed(candidate)
        return self._text()

    def _typed(self, physical: PhysicalType) -> TypeResult:
        result = TypeResult(
            physical_type=physical,
            postgres_type=POSTGRES_TYPES[physical],
            non_null_count=self.non_null,
            null_count=self.nulls,
        )
        if physical is PhysicalType.CURRENCY:
            result.semantic_type = "currency"
            result.currency_symbols = sorted(self._symbols)
        if physical is PhysicalType.DATETIME and self._tz_values:
            result.postgres_type = "timestamptz"
        if physical in (PhysicalType.DATE, PhysicalType.DATETIME):
            result.date_order = self._date_order()
            if self._slash_dates and self._dmy_ok and self._mdy_ok:
                result.warnings.append(
                    "ambiguous_date_order: no value proves day/month order; loaded as day-first"
                )
        return result

    def _date_order(self) -> str:
        if not self._slash_dates:
            return "ymd"
        return "dmy" if self._dmy_ok else "mdy"

    def _text(self, *, semantic: str | None = None, warning: str | None = None) -> TypeResult:
        result = TypeResult(
            physical_type=PhysicalType.TEXT,
            postgres_type="text",
            non_null_count=self.non_null,
            null_count=self.nulls,
            semantic_type=semantic,
        )
        if warning:
            result.warnings.append(warning)
        for candidate in _PRECEDENCE:
            misses = self._misses[candidate]
            if candidate in self._alive and misses and self.non_null >= 20:
                share = 1 - misses / self.non_null
                if share >= NEAR_MISS_RATIO:
                    result.near_misses.append(
                        {
                            "type": candidate.value,
                            "matching_share": round(share, 4),
                            "non_matching_count": misses,
                            "samples": self._samples[candidate],
                        }
                    )
        return result


# ----------------------------------------------------------------------------- converters

Converter = Callable[[str], str | None]


def converter_for(result: TypeResult) -> Converter:
    """Return raw-string -> canonical-string (or None for NULL) for COPY."""
    physical = result.physical_type

    def nullable(convert: Callable[[str], str]) -> Converter:
        def wrapped(raw: str) -> str | None:
            value = raw.strip()
            if value.lower() in NULL_TOKENS:
                return None
            return convert(value)

        return wrapped

    if physical is PhysicalType.BOOLEAN:
        return nullable(lambda v: "true" if v.lower() in TRUE_TOKENS else "false")
    if physical in (PhysicalType.INTEGER, PhysicalType.DECIMAL):
        return nullable(lambda v: v.replace(",", ""))
    if physical is PhysicalType.CURRENCY:
        return nullable(_currency_to_number)
    if physical is PhysicalType.DATE:
        order = result.date_order or "ymd"
        return nullable(lambda v: _to_iso_date(v, order))
    if physical is PhysicalType.DATETIME:
        order = result.date_order or "ymd"
        return nullable(lambda v: v if _ISO_DATETIME.match(v) else _to_iso_date(v, order))

    def text(raw: str) -> str | None:
        value = raw.strip()
        return None if value.lower() in NULL_TOKENS else value

    return text


def _currency_to_number(value: str) -> str:
    match = _CURRENCY.match(value)
    if match is None:  # pragma: no cover - detection guarantees a match
        raise ValueError(value)
    number = match.group("num").replace(",", "")
    negative = bool(match.group("neg1") or match.group("neg2")) or value.startswith("(")
    return f"-{number}" if negative else number


def _to_iso_date(value: str, order: str) -> str:
    iso = _ISO_DATE.match(value)
    if iso:
        return f"{int(iso.group(1)):04d}-{int(iso.group(2)):02d}-{int(iso.group(3)):02d}"
    slash = _DMY_OR_MDY.match(value)
    if slash is None:  # pragma: no cover - detection guarantees a match
        raise ValueError(value)
    first, second, year = int(slash.group(1)), int(slash.group(2)), int(slash.group(3))
    day, month = (second, first) if order == "mdy" else (first, second)
    return f"{year:04d}-{month:02d}-{day:02d}"


# ----------------------------------------------------------------------------- text semantics


def classify_text_column(
    *, non_null: int, distinct: int, has_whitespace: bool, max_length: int
) -> str:
    """Decide category / identifier / free_text from database statistics.

    * category: few distinct values, each repeated (region, status);
    * identifier: short single-token codes - unique keys (order numbers) and
      repeated references alike (a customer code appearing on many orders);
    * free_text: everything else (names with spaces, comments).

    This is a heuristic first guess; data stewards can correct it in the
    catalog (Phase 3).
    """
    if non_null == 0:
        return "empty"
    ratio = distinct / non_null
    if distinct <= 50 and ratio <= 0.5:
        return "category"
    if not has_whitespace and max_length <= 64 and distinct > 50:
        return "identifier"
    return "free_text"
