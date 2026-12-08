"""Turning measurements into issues and a quality score (FR-DQ-05). Pure functions.

Score (0-100) - a weighted average of four classic data quality dimensions::

    completeness  1 - missing cells / all cells                    weight 0.35
    validity      mean pass ratio of the dataset's rules (1 if none) weight 0.35
    uniqueness    1 - exact duplicate rows / rows                  weight 0.20
    conformance   1 - malformed source rows / source rows          weight 0.10

Why a decomposed score: a single number hides *why* data is bad. The report
keeps every component so a steward sees "validity 0.62" and drills into the
rule that failed. ``passed`` is separate from the score: any **blocking**
issue fails the report, however high the score (a 99 % score with negative
revenue in a finance table must not be certified).
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from insight_engine.domain.enums import QualitySeverity

WEIGHTS = {"completeness": 0.35, "validity": 0.35, "uniqueness": 0.20, "conformance": 0.10}
HIGH_MISSING_RATIO = 0.20


@dataclass
class Issue:
    check_type: str
    severity: QualitySeverity
    violation_count: int
    message: str
    column_name: str | None = None
    rule_id: str | None = None
    samples: list[dict[str, Any]] = field(default_factory=list)


@dataclass(frozen=True)
class ColumnMissing:
    name: str
    null_count: int


@dataclass(frozen=True)
class OutlierSummary:
    column: str
    iqr_count: int
    samples: list[dict[str, Any]]


@dataclass
class Assessment:
    score: float
    passed: bool
    components: dict[str, float]
    issues: list[Issue]

    def count(self, severity: QualitySeverity) -> int:
        return sum(1 for issue in self.issues if issue.severity is severity)


def missing_issues(columns: list[ColumnMissing], row_count: int) -> list[Issue]:
    issues = []
    for column in columns:
        if not column.null_count or not row_count:
            continue
        ratio = column.null_count / row_count
        high = ratio >= HIGH_MISSING_RATIO
        issues.append(
            Issue(
                check_type="missing_values",
                severity=QualitySeverity.WARNING if high else QualitySeverity.INFO,
                violation_count=column.null_count,
                column_name=column.name,
                message=f"{column.null_count:,} of {row_count:,} values missing ({ratio:.1%})",
            )
        )
    return issues


def duplicate_issue(extra_rows: int, groups: int, samples: list[dict[str, Any]]) -> list[Issue]:
    if not extra_rows:
        return []
    return [
        Issue(
            check_type="exact_duplicates",
            severity=QualitySeverity.WARNING,
            violation_count=extra_rows,
            message=(
                f"{extra_rows:,} rows repeat an earlier row exactly "
                f"({groups:,} distinct rows affected)"
            ),
            samples=samples,
        )
    ]


def malformed_issue(malformed: int, samples: list[dict[str, Any]]) -> list[Issue]:
    if not malformed:
        return []
    return [
        Issue(
            check_type="malformed_rows",
            severity=QualitySeverity.WARNING,
            violation_count=malformed,
            message=f"{malformed:,} source rows had the wrong number of fields and were not loaded",
            samples=samples,
        )
    ]


def outlier_issues(outliers: list[OutlierSummary]) -> list[Issue]:
    return [
        Issue(
            check_type="outliers",
            severity=QualitySeverity.INFO,
            violation_count=o.iqr_count,
            column_name=o.column,
            message=f"{o.iqr_count:,} values outside the IQR fences",
            samples=o.samples,
        )
        for o in outliers
        if o.iqr_count
    ]


def assess(
    *,
    row_count: int,
    column_count: int,
    null_cells: int,
    duplicate_rows: int,
    malformed_rows: int,
    rule_pass_ratios: list[float],
    issues: list[Issue],
) -> Assessment:
    cells = row_count * column_count
    components = {
        "completeness": 1 - null_cells / cells if cells else 1.0,
        "validity": sum(rule_pass_ratios) / len(rule_pass_ratios) if rule_pass_ratios else 1.0,
        "uniqueness": 1 - duplicate_rows / row_count if row_count else 1.0,
        "conformance": (
            1 - malformed_rows / (row_count + malformed_rows) if row_count + malformed_rows else 1.0
        ),
    }
    components = {k: round(max(0.0, min(1.0, v)), 6) for k, v in components.items()}
    score = round(100 * sum(WEIGHTS[k] * v for k, v in components.items()), 2)
    passed = not any(issue.severity is QualitySeverity.BLOCKING for issue in issues)
    return Assessment(score=score, passed=passed, components=components, issues=issues)
