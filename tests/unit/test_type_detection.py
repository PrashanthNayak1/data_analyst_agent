"""Type detection: a labelled fixture set with an accuracy target, plus edge cases."""

from __future__ import annotations

import pytest

from insight_engine.ingestion.type_detection import (
    ColumnTypeDetector,
    PhysicalType,
    TypeResult,
    classify_text_column,
    converter_for,
)


def detect(values: list[str]) -> TypeResult:
    detector = ColumnTypeDetector()
    for value in values:
        detector.observe(value)
    return detector.result()


# (column values, expected physical type, expected semantic type or None)
LABELLED: list[tuple[list[str], PhysicalType, str | None]] = [
    (["true", "false", "yes", "no"], PhysicalType.BOOLEAN, None),
    (["Y", "N", "", "y"], PhysicalType.BOOLEAN, None),
    (["0", "1", "1", "0"], PhysicalType.INTEGER, None),
    (["1", "22", "-333", "+4"], PhysicalType.INTEGER, None),
    (["1,234", "56", "7,890,123"], PhysicalType.INTEGER, None),
    (["10", "NA", "20", "null", ""], PhysicalType.INTEGER, None),
    (["00501", "02134", "10001"], PhysicalType.TEXT, "identifier"),
    (["99999999999999999999", "1"], PhysicalType.DECIMAL, None),
    (["1.5", "2", "-3.25", ".5"], PhysicalType.DECIMAL, None),
    (["1,234.50", "99.99"], PhysicalType.DECIMAL, None),
    (["1e5", "2.5E-3"], PhysicalType.DECIMAL, None),
    (["$1,234.50", "$99", "$0.99"], PhysicalType.CURRENCY, "currency"),
    (["€10", "20 €", "€ 30.5"], PhysicalType.CURRENCY, "currency"),
    (["(1,000.00) USD", "250 USD"], PhysicalType.CURRENCY, "currency"),
    (["₹500", "-₹20"], PhysicalType.CURRENCY, "currency"),
    (["2026-01-31", "2026-02-01", "2025-12-31"], PhysicalType.DATE, None),
    (["2026/1/5", "2026/12/25"], PhysicalType.DATE, None),
    (["31/01/2026", "15/02/2026"], PhysicalType.DATE, None),
    (["01/31/2026", "02/15/2026"], PhysicalType.DATE, None),
    (["01.02.2026", "13.02.2026"], PhysicalType.DATE, None),
    (["2026-01-31 10:15:00", "2026-02-01T08:00"], PhysicalType.DATETIME, None),
    (["2026-01-31T10:15:00Z", "2026-02-01T08:00:00+05:30"], PhysicalType.DATETIME, None),
    (["2026-01-31", "2026-01-31 12:00:00"], PhysicalType.DATETIME, None),
    (["North", "South", "East"], PhysicalType.TEXT, None),
    (["abc", "1", "2"], PhysicalType.TEXT, None),
    (["2026-02-30", "2026-01-01"], PhysicalType.TEXT, None),
    (["31/13/2026", "01/01/2026"], PhysicalType.TEXT, None),
    (["", "NA", "null"], PhysicalType.TEXT, "empty"),
    (["2026-01-31T10:00Z", "2026-01-31T10:00"], PhysicalType.TEXT, None),
    (["1.2.3", "4.5.6"], PhysicalType.TEXT, None),
    (["$5", "five dollars"], PhysicalType.TEXT, None),
    (["1 234", "5"], PhysicalType.TEXT, None),
]


def test_labelled_fixture_accuracy_is_at_least_95_percent() -> None:
    failures = []
    for values, physical, semantic in LABELLED:
        result = detect(values)
        if (result.physical_type, result.semantic_type) != (physical, semantic):
            failures.append((values, result.physical_type, result.semantic_type))
    accuracy = 1 - len(failures) / len(LABELLED)
    assert accuracy >= 0.95, failures


@pytest.mark.parametrize(("values", "physical", "semantic"), LABELLED)
def test_each_labelled_column(
    values: list[str], physical: PhysicalType, semantic: str | None
) -> None:
    result = detect(values)
    assert (result.physical_type, result.semantic_type) == (physical, semantic)


def test_counts_nulls_and_non_nulls() -> None:
    result = detect(["1", "", "NA", "2"])
    assert (result.non_null_count, result.null_count) == (2, 2)


def test_date_order_is_inferred_from_evidence() -> None:
    assert detect(["31/01/2026", "05/02/2026"]).date_order == "dmy"
    assert detect(["01/31/2026", "02/05/2026"]).date_order == "mdy"
    assert detect(["2026-01-31"]).date_order == "ymd"


def test_ambiguous_date_order_is_flagged() -> None:
    result = detect(["01/02/2026", "03/04/2026"])
    assert result.physical_type is PhysicalType.DATE
    assert any("ambiguous_date_order" in w for w in result.warnings)


def test_timezone_aware_datetimes_use_timestamptz() -> None:
    assert detect(["2026-01-31T10:00:00Z"]).postgres_type == "timestamptz"
    assert detect(["2026-01-31T10:00:00"]).postgres_type == "timestamp"


def test_near_miss_reported_with_samples() -> None:
    values = [str(i) for i in range(99)] + ["N/A ok"]
    result = detect(values)
    assert result.physical_type is PhysicalType.TEXT
    integer_miss = next(m for m in result.near_misses if m["type"] == "integer")
    assert integer_miss["non_matching_count"] == 1
    assert integer_miss["samples"] == ["N/A ok"]


def test_candidate_dropped_after_many_misses_is_not_a_near_miss() -> None:
    values = [f"name {i}" for i in range(100)]
    assert detect(values).near_misses == []


@pytest.mark.parametrize(
    ("values", "raw", "expected"),
    [
        (["yes", "no"], "Yes", "true"),
        (["1,234"], "1,234", "1234"),
        (["$1,234.50"], "$1,234.50", "1234.50"),
        (["$5", "(10.00) USD"], "(10.00) USD", "-10.00"),
        (["$5", "-$3"], "-$3", "-3"),
        (["31/01/2026", "5/2/2026"], "5/2/2026", "2026-02-05"),
        (["01/31/2026", "2/5/2026"], "2/5/2026", "2026-02-05"),
        (["2026/1/5"], "2026/1/5", "2026-01-05"),
        (["2026-01-31 10:00", "2026-02-01"], "2026-01-31 10:00", "2026-01-31 10:00"),
        (["2026-01-31 10:00", "31/01/2026"], "31/01/2026", "2026-01-31"),
        (["a", "b"], "  a  ", "a"),
        (["1", "2"], "NA", None),
        (["a", "b"], "null", None),
    ],
)
def test_converters_produce_canonical_text(
    values: list[str], raw: str, expected: str | None
) -> None:
    assert converter_for(detect(values))(raw) == expected


@pytest.mark.parametrize(
    ("stats", "expected"),
    [
        ({"non_null": 0, "distinct": 0, "has_whitespace": False, "max_length": 0}, "empty"),
        ({"non_null": 1000, "distinct": 4, "has_whitespace": False, "max_length": 5}, "category"),
        (
            {"non_null": 1000, "distinct": 1000, "has_whitespace": False, "max_length": 12},
            "identifier",
        ),
        (
            {"non_null": 1000, "distinct": 990, "has_whitespace": True, "max_length": 300},
            "free_text",
        ),
        (
            {"non_null": 1000, "distinct": 300, "has_whitespace": True, "max_length": 20},
            "free_text",
        ),
        # Repeated reference codes (found by the 1M-row benchmark): a customer
        # code on many orders is an identifier, not free text.
        (
            {"non_null": 1_000_000, "distinct": 50_000, "has_whitespace": False, "max_length": 7},
            "identifier",
        ),
        (
            {"non_null": 1000, "distinct": 900, "has_whitespace": False, "max_length": 500},
            "free_text",
        ),
    ],
)
def test_classify_text_column(stats: dict[str, int | bool], expected: str) -> None:
    assert classify_text_column(**stats) == expected  # type: ignore[arg-type]
