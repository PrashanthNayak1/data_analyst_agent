"""Quality scoring, rule configuration validation and the synthetic data generator."""

from __future__ import annotations

from pathlib import Path

import pytest

from insight_engine.core.errors import ValidationFailedError
from insight_engine.domain.enums import QualitySeverity
from insight_engine.quality import assessment, rules
from insight_engine.quality.profiling import period_grain
from insight_engine.synthetic.retail import HEADER, generate_retail_orders, main

# ----------------------------------------------------------------------------- scoring


def test_perfect_data_scores_100_and_passes() -> None:
    result = assessment.assess(
        row_count=100,
        column_count=5,
        null_cells=0,
        duplicate_rows=0,
        malformed_rows=0,
        rule_pass_ratios=[],
        issues=[],
    )
    assert (result.score, result.passed) == (100.0, True)
    assert result.components == {
        "completeness": 1.0,
        "validity": 1.0,
        "uniqueness": 1.0,
        "conformance": 1.0,
    }


def test_score_is_weighted_by_dimension() -> None:
    result = assessment.assess(
        row_count=100,
        column_count=4,
        null_cells=40,  # completeness 0.9
        duplicate_rows=10,  # uniqueness 0.9
        malformed_rows=0,
        rule_pass_ratios=[1.0, 0.5],  # validity 0.75
        issues=[],
    )
    expected = 100 * (0.35 * 0.9 + 0.35 * 0.75 + 0.20 * 0.9 + 0.10 * 1.0)
    assert result.score == pytest.approx(expected, abs=0.01)


def test_any_blocking_issue_fails_the_report_regardless_of_score() -> None:
    blocking = assessment.Issue("rule:range", QualitySeverity.BLOCKING, 1, "negative revenue")
    result = assessment.assess(
        row_count=1_000_000,
        column_count=10,
        null_cells=0,
        duplicate_rows=0,
        malformed_rows=0,
        rule_pass_ratios=[0.999999],
        issues=[blocking],
    )
    assert result.score > 99
    assert result.passed is False
    assert result.count(QualitySeverity.BLOCKING) == 1


def test_empty_table_does_not_divide_by_zero() -> None:
    result = assessment.assess(
        row_count=0,
        column_count=3,
        null_cells=0,
        duplicate_rows=0,
        malformed_rows=0,
        rule_pass_ratios=[],
        issues=[],
    )
    assert result.score == 100.0


def test_issue_builders() -> None:
    missing = assessment.missing_issues(
        [
            assessment.ColumnMissing("a", 0),
            assessment.ColumnMissing("b", 5),
            assessment.ColumnMissing("c", 30),
        ],
        row_count=100,
    )
    assert [(i.column_name, i.severity) for i in missing] == [
        ("b", QualitySeverity.INFO),
        ("c", QualitySeverity.WARNING),  # >= 20 % missing
    ]
    assert assessment.duplicate_issue(0, 0, []) == []
    assert assessment.duplicate_issue(3, 2, [])[0].violation_count == 3
    assert assessment.malformed_issue(0, []) == []
    assert assessment.malformed_issue(2, [{"line": 5}])[0].samples == [{"line": 5}]
    outliers = assessment.outlier_issues(
        [assessment.OutlierSummary("q", 0, []), assessment.OutlierSummary("p", 4, [])]
    )
    assert [(i.column_name, i.violation_count) for i in outliers] == [("p", 4)]


# ----------------------------------------------------------------------------- rule configs

COLUMNS = {"amount": "numeric", "day": "date", "name": "text", "qty": "bigint"}


@pytest.mark.parametrize(
    ("rule_type", "config"),
    [
        ("not_null", {"column": "name"}),
        ("range", {"column": "amount", "min": 0}),
        ("range", {"column": "day", "min": "2026-01-01", "max": "2026-12-31"}),
        ("allowed_values", {"column": "name", "values": ["a", "b"]}),
        ("regex", {"column": "name", "pattern": "^[A-Z]{3}$"}),
        ("unique", {"columns": ["name", "day"]}),
        ("freshness", {"column": "day", "max_age_days": 7}),
    ],
)
def test_valid_rule_configs(rule_type: str, config: dict[str, object]) -> None:
    parsed = rules.parse_config(rule_type, config)
    rules.check_against_columns(parsed, COLUMNS)


@pytest.mark.parametrize(
    ("rule_type", "config", "message"),
    [
        ("not_null", {}, "column"),
        ("not_null", {"column": "name", "extra": 1}, "extra"),
        ("range", {"column": "amount"}, "min, max or both"),
        ("allowed_values", {"column": "name", "values": []}, "values"),
        ("regex", {"column": "name", "pattern": "(unclosed"}, "invalid regular expression"),
        ("unique", {"columns": []}, "columns"),
        ("freshness", {"column": "day", "max_age_days": -1}, "max_age_days"),
    ],
)
def test_invalid_rule_configs(rule_type: str, config: dict[str, object], message: str) -> None:
    with pytest.raises(ValidationFailedError, match=message):
        rules.parse_config(rule_type, config)


@pytest.mark.parametrize(
    ("rule_type", "config", "message"),
    [
        ("not_null", {"column": "missing"}, "Unknown column"),
        ("unique", {"columns": ["name", "nope"]}, "Unknown column"),
        ("range", {"column": "name", "min": 1}, "numeric, date or timestamp"),
        ("range", {"column": "amount", "min": "ten"}, "must be numbers"),
        ("range", {"column": "day", "max": "31/01/2026"}, "ISO date"),
        ("freshness", {"column": "qty", "max_age_days": 1}, "date or timestamp"),
    ],
)
def test_rules_checked_against_column_types(
    rule_type: str, config: dict[str, object], message: str
) -> None:
    parsed = rules.parse_config(rule_type, config)
    with pytest.raises(ValidationFailedError, match=message):
        rules.check_against_columns(parsed, COLUMNS)


def test_referenced_columns() -> None:
    assert rules.referenced_columns(rules.parse_config("unique", {"columns": ["a", "b"]})) == [
        "a",
        "b",
    ]
    assert rules.referenced_columns(rules.parse_config("not_null", {"column": "a"})) == ["a"]


def test_period_grain() -> None:
    import datetime as dt

    day = dt.date(2026, 1, 1)
    assert period_grain(day, day + dt.timedelta(days=30)) == "day"
    assert period_grain(day, day + dt.timedelta(days=400)) == "month"
    assert period_grain(dt.datetime(2000, 1, 1), dt.datetime(2026, 1, 1)) == "year"
    assert period_grain(None, None) == "month"


# ----------------------------------------------------------------------------- synthetic data


def test_generator_is_deterministic_and_records_truth() -> None:
    first = generate_retail_orders(500, seed=7)
    second = generate_retail_orders(500, seed=7)
    assert first.rows == second.rows
    assert generate_retail_orders(500, seed=8).rows != first.rows

    truth = first.truth
    assert truth.rows == 500 + 10 + 5
    assert truth.exact_duplicate_rows >= 10
    assert truth.order_id_duplicate_rows == 15  # every planted row repeats an order_id
    assert len(truth.outlier_order_ids) == 5
    assert truth.missing["order_id"] == 0
    assert truth.missing["region"] > 0
    assert sum(sum(m.values()) for m in truth.missing_by_month.values()) == sum(
        truth.missing.values()
    )
    assert all(len(row) == len(HEADER) for row in first.rows)


def test_generator_validates_arguments() -> None:
    with pytest.raises(ValueError, match="outliers"):
        generate_retail_orders(2, outliers=5)


def test_generator_cli_writes_csv(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    out = tmp_path / "orders.csv"
    assert main(["--rows", "50", "--out", str(out)]) == 0
    assert out.read_text(encoding="utf-8").splitlines()[0] == ",".join(HEADER)
    assert "Wrote 65 rows" in capsys.readouterr().out
