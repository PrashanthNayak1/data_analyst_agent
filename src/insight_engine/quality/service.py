"""Quality use cases and the ``assess_version`` job.

Flow: when a version becomes ready, the ingestion job enqueues
``assess_version`` in the same transaction. The worker then

1. reads the version's columns and the dataset's enabled rules (``ie_app``);
2. profiles columns, analyses missingness and duplicates, evaluates rules -
   all in SQL, in a **read-only** transaction on the warehouse (``ie_ingest``);
3. stores column profiles, a quality report and its issues in one unit of work.

Data stewards can add rules and re-run the assessment at any time; each run
creates a new report, so the history of quality decisions is kept.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from typing import Any

import psycopg
from sqlalchemy import case, delete, select
from sqlalchemy.orm import Session, sessionmaker

from insight_engine.catalog import pii
from insight_engine.catalog.access import (
    editable_dataset,
    readable_dataset,
    readable_dataset_with_access,
    require_steward,
)
from insight_engine.catalog.columns import (
    ColumnView,
    column_views,
    mask_issue_samples,
    pii_column_names,
)
from insight_engine.catalog.lineage import add_lineage_edge
from insight_engine.core.errors import (
    ConflictError,
    NotFoundError,
    ValidationFailedError,
)
from insight_engine.core.ids import uuid7
from insight_engine.core.logging import get_logger
from insight_engine.domain.enums import (
    DatasetVersionStatus,
    LineageNodeType,
    QualityRuleType,
    QualitySeverity,
)
from insight_engine.iam.context import SecurityContext
from insight_engine.jobs import queue
from insight_engine.jobs.queue import ClaimedJob
from insight_engine.persistence.database import libpq_url
from insight_engine.persistence.models import (
    AuditEvent,
    ColumnProfile,
    Dataset,
    DatasetColumn,
    DatasetVersion,
    Organization,
    QualityIssue,
    QualityReport,
    QualityRule,
)
from insight_engine.persistence.unit_of_work import UnitOfWork
from insight_engine.quality import assessment, profiling, rules
from insight_engine.quality.profiling import TEMPORAL_TYPES, ColumnSpec
from insight_engine.quality.rules import ReferenceTarget

ASSESS_JOB_TYPE = "assess_version"
PROFILE_STATEMENT_TIMEOUT_MS = 10 * 60 * 1000
SEVERITY_ORDER = {"blocking": 0, "warning": 1, "info": 2}

log = get_logger(__name__)


def enqueue_assessment(
    session: Session, org_id: uuid.UUID, version_id: uuid.UUID, *, manual: bool
) -> uuid.UUID:
    """Queue an assessment. Automatic runs are idempotent per version; manual runs are new."""
    suffix = uuid7().hex if manual else "auto"
    job_id, _ = queue.enqueue(
        session,
        org_id=org_id,
        job_type=ASSESS_JOB_TYPE,
        payload={"version_id": str(version_id)},
        idempotency_key=f"assess:{version_id}:{suffix}",
    )
    return job_id


# ----------------------------------------------------------------------------- the job


@dataclass(frozen=True)
class _Inputs:
    schema: str
    table: str
    columns: list[tuple[uuid.UUID, ColumnSpec]]
    rules: list[QualityRule]
    malformed_count: int
    malformed_samples: list[dict[str, Any]]
    references: dict[uuid.UUID, ReferenceTarget]


class QualityAssessor:
    """Job handler for ``assess_version``."""

    def __init__(self, session_factory: sessionmaker[Session], ingest_database_url: str) -> None:
        self._session_factory = session_factory
        self._ingest_url = libpq_url(ingest_database_url)

    def __call__(self, job: ClaimedJob) -> dict[str, Any]:
        version_id = uuid.UUID(job.payload["version_id"])
        inputs = self._load_inputs(job.org_id, version_id)
        specs = [spec for _, spec in inputs.columns]
        names = [spec.name for spec in specs]

        with psycopg.connect(
            self._ingest_url,
            options=f"-c statement_timeout={PROFILE_STATEMENT_TIMEOUT_MS}",
            application_name="insight_engine_quality",
            connect_timeout=5,
        ) as conn:
            # Assessment only reads: the database enforces that for us.
            conn.read_only = True
            stats = profiling.profile_columns(conn, inputs.schema, inputs.table, specs)
            row_count = stats[0].row_count if stats else 0
            time_column = next((s.name for s in specs if s.postgres_type in TEMPORAL_TYPES), None)
            by_period: dict[str, Any] | None = None
            if time_column is not None:
                time_stats = next(s for s in stats if s.name == time_column)
                grain = str(time_stats.details.get("histogram_grain", "month"))
                by_period = {
                    "time_column": time_column,
                    "grain": grain,
                    "periods": profiling.missing_by_period(
                        conn,
                        inputs.schema,
                        inputs.table,
                        time_column,
                        [n for n in names if n != time_column],
                        grain,
                    ),
                }
            duplicates = profiling.find_duplicates(conn, inputs.schema, inputs.table, names)
            pii_found = pii.detect(
                conn, inputs.schema, inputs.table, [(s.name, s.postgres_type) for s in specs]
            )
            rule_issues, pass_ratios = self._evaluate_rules(conn, inputs, specs, row_count)

        issues = [
            *assessment.malformed_issue(inputs.malformed_count, inputs.malformed_samples),
            *assessment.duplicate_issue(
                duplicates.extra_rows, duplicates.groups, duplicates.samples
            ),
            *assessment.missing_issues(
                [assessment.ColumnMissing(s.name, s.null_count) for s in stats], row_count
            ),
            *assessment.outlier_issues(
                [
                    assessment.OutlierSummary(
                        s.name, s.outliers["iqr"]["count"], s.outliers["samples"]
                    )
                    for s in stats
                    if s.outliers
                ]
            ),
            *rule_issues,
        ]
        result = assessment.assess(
            row_count=row_count,
            column_count=len(specs),
            null_cells=sum(s.null_count for s in stats),
            duplicate_rows=duplicates.extra_rows,
            malformed_rows=inputs.malformed_count,
            rule_pass_ratios=pass_ratios,
            issues=issues,
        )
        summary = {
            "components": result.components,
            "row_count": row_count,
            "column_count": len(specs),
            "missing": {
                "by_column": {s.name: s.null_count for s in stats},
                "total_cells": row_count * len(specs),
                "by_period": by_period,
            },
            "duplicates": {
                "exact": {
                    "extra_rows": duplicates.extra_rows,
                    "groups": duplicates.groups,
                    "samples": duplicates.samples,
                }
            },
            "rules_evaluated": len(pass_ratios),
            "pii_suggested_columns": sorted(pii_found),
        }
        report_id = self._store(job, version_id, inputs, stats, result, summary, pii_found)
        return {
            "version_id": str(version_id),
            "report_id": str(report_id),
            "score": result.score,
            "passed": result.passed,
            "issues": len(result.issues),
        }

    def _load_inputs(self, org_id: uuid.UUID, version_id: uuid.UUID) -> _Inputs:
        with UnitOfWork(self._session_factory, org_id) as uow:
            s = uow.session
            version = s.get(DatasetVersion, version_id)
            if version is None or version.status != DatasetVersionStatus.READY.value:
                raise NotFoundError("The dataset version is not available for assessment.")
            schema = s.scalars(
                select(Organization.warehouse_schema).where(Organization.id == org_id)
            ).one()
            columns = s.scalars(
                select(DatasetColumn)
                .where(DatasetColumn.version_id == version_id)
                .order_by(DatasetColumn.ordinal)
            ).all()
            dataset_rules = list(
                s.scalars(
                    select(QualityRule)
                    .where(QualityRule.dataset_id == version.dataset_id, QualityRule.enabled)
                    .order_by(QualityRule.created_at, QualityRule.id)
                )
            )
            report = version.ingestion_report or {}
            references = self._references(s, dataset_rules)
            return _Inputs(
                schema=schema,
                table=version.warehouse_table or "",
                columns=[(c.id, ColumnSpec(c.name, c.physical_type)) for c in columns],
                rules=dataset_rules,
                malformed_count=version.malformed_row_count or 0,
                malformed_samples=list(report.get("malformed", {}).get("samples", [])),
                references=references,
            )

    @staticmethod
    def _references(
        s: Session, dataset_rules: list[QualityRule]
    ) -> dict[uuid.UUID, ReferenceTarget]:
        """Current view and column types of every dataset a referential rule points at."""
        found: dict[uuid.UUID, ReferenceTarget] = {}
        for rule in dataset_rules:
            if rule.rule_type != QualityRuleType.REFERENTIAL.value:
                continue
            try:
                ref_id = uuid.UUID(str(rule.config.get("ref_dataset_id")))
            except ValueError:
                continue  # reported as a rule error when the config is parsed
            target = reference_target(s, ref_id)
            if target is not None:
                found[ref_id] = target
        return found

    @staticmethod
    def _evaluate_rules(
        conn: psycopg.Connection, inputs: _Inputs, specs: list[ColumnSpec], row_count: int
    ) -> tuple[list[assessment.Issue], list[float]]:
        column_types = {spec.name: spec.postgres_type for spec in specs}
        issues: list[assessment.Issue] = []
        pass_ratios: list[float] = []
        for rule in inputs.rules:
            try:
                config = rules.parse_config(rule.rule_type, rule.config)
                rules.check_against_columns(config, column_types)
                if isinstance(config, rules.ReferentialConfig):
                    ref = inputs.references.get(config.ref_dataset_id)
                    if ref is not None:
                        rules.check_reference(config, column_types, ref.column_types)
                with conn.transaction():  # savepoint: one broken rule cannot abort the others
                    outcome = rules.evaluate(
                        conn, inputs.schema, inputs.table, config, row_count, inputs.references
                    )
            except (ValidationFailedError, psycopg.Error) as exc:
                message = (
                    exc.public_message
                    if isinstance(exc, ValidationFailedError)
                    else (str(exc).splitlines()[0])
                )
                issues.append(
                    assessment.Issue(
                        check_type="rule_error",
                        severity=QualitySeverity.WARNING,
                        violation_count=0,
                        rule_id=str(rule.id),
                        message=f"Rule {rule.name!r} could not be evaluated: {message}",
                    )
                )
                continue
            pass_ratios.append(outcome.pass_ratio)
            if outcome.violation_count:
                columns = rules.referenced_columns(config)
                issues.append(
                    assessment.Issue(
                        check_type=f"rule:{rule.rule_type}",
                        severity=QualitySeverity(rule.severity),
                        violation_count=outcome.violation_count,
                        column_name=columns[0] if len(columns) == 1 else None,
                        rule_id=str(rule.id),
                        message=(
                            f"Rule {rule.name!r}: {outcome.violation_count:,} violations "
                            f"({outcome.detail})"
                        ),
                        samples=outcome.samples,
                    )
                )
        return issues, pass_ratios

    def _store(
        self,
        job: ClaimedJob,
        version_id: uuid.UUID,
        inputs: _Inputs,
        stats: list[profiling.ColumnStats],
        result: assessment.Assessment,
        summary: dict[str, Any],
        pii_found: dict[str, pii.PiiSuggestion],
    ) -> uuid.UUID:
        column_ids = {spec.name: column_id for column_id, spec in inputs.columns}
        report_id = uuid7()
        with UnitOfWork(self._session_factory, job.org_id) as uow:
            s = uow.session
            # Profiles describe the data, which never changes: replace, don't accumulate.
            s.execute(delete(ColumnProfile).where(ColumnProfile.version_id == version_id))
            s.add_all(
                ColumnProfile(
                    id=uuid7(),
                    org_id=job.org_id,
                    version_id=version_id,
                    column_id=column_ids[st.name],
                    row_count=st.row_count,
                    null_count=st.null_count,
                    distinct_count=st.distinct_count,
                    min_value=st.min_value,
                    max_value=st.max_value,
                    mean=st.mean,
                    median=st.median,
                    stddev=st.stddev,
                    top_values=st.top_values,
                    histogram=st.histogram,
                    outliers=st.outliers,
                    details=(
                        {**st.details, "pii_suggestion": pii_found[st.name].as_dict()}
                        if st.name in pii_found
                        else st.details
                    ),
                )
                for st in stats
            )
            s.add(
                QualityReport(
                    id=report_id,
                    org_id=job.org_id,
                    version_id=version_id,
                    score=result.score,
                    passed=result.passed,
                    blocking_count=result.count(QualitySeverity.BLOCKING),
                    warning_count=result.count(QualitySeverity.WARNING),
                    info_count=result.count(QualitySeverity.INFO),
                    summary=summary,
                    job_id=job.id,
                )
            )
            s.flush()  # the report row must exist before its issues reference it
            s.add_all(
                QualityIssue(
                    id=uuid7(),
                    org_id=job.org_id,
                    report_id=report_id,
                    rule_id=uuid.UUID(issue.rule_id) if issue.rule_id else None,
                    check_type=issue.check_type,
                    column_name=issue.column_name,
                    severity=issue.severity.value,
                    violation_count=issue.violation_count,
                    message=issue.message,
                    samples=issue.samples,
                )
                for issue in result.issues
            )
            add_lineage_edge(
                s,
                job.org_id,
                (LineageNodeType.DATASET_VERSION, version_id),
                (LineageNodeType.QUALITY_REPORT, report_id),
                "assessed_by",
            )
        return report_id


# ----------------------------------------------------------------------------- helpers


def reference_target(s: Session, dataset_id: uuid.UUID) -> ReferenceTarget | None:
    """The current view of a dataset, for referential rules (None if it has no version)."""
    dataset = s.get(Dataset, dataset_id)
    if dataset is None or dataset.current_version_id is None:
        return None
    version_no = s.scalar(
        select(DatasetVersion.version_no).where(DatasetVersion.id == dataset.current_version_id)
    )
    types = {
        c.name: c.physical_type
        for c in s.scalars(
            select(DatasetColumn).where(DatasetColumn.version_id == dataset.current_version_id)
        )
    }
    return ReferenceTarget(dataset.warehouse_view, int(version_no or 0), types)


# ----------------------------------------------------------------------------- use cases


def _current_columns(s: Session, dataset: Dataset) -> dict[str, str]:
    if dataset.current_version_id is None:
        raise ConflictError("The dataset has no loaded version yet.")
    return {
        c.name: c.physical_type
        for c in s.scalars(
            select(DatasetColumn).where(DatasetColumn.version_id == dataset.current_version_id)
        )
    }


def _audit(
    s: Session, context: SecurityContext, action: str, target: str, details: dict[str, Any]
) -> None:
    s.add(
        AuditEvent(
            id=uuid7(),
            org_id=context.org_id,
            actor_user_id=context.user_id,
            action=action,
            target_type="dataset",
            target_id=target,
            details=details,
        )
    )


def create_rule(
    session_factory: sessionmaker[Session],
    context: SecurityContext,
    dataset_id: uuid.UUID,
    *,
    name: str,
    rule_type: str,
    config: dict[str, Any],
    severity: QualitySeverity,
) -> QualityRule:
    require_steward(context, "manage quality rules")
    clean_name = name.strip()
    if not 1 <= len(clean_name) <= 100:
        raise ValidationFailedError("Rule names must be 1-100 characters.")
    parsed = rules.parse_config(rule_type, config)
    with UnitOfWork(session_factory, context.org_id) as uow:
        s = uow.session
        dataset = editable_dataset(s, context, dataset_id, "manage quality rules")
        column_types = _current_columns(s, dataset)
        rules.check_against_columns(parsed, column_types)
        if isinstance(parsed, rules.ReferentialConfig):
            if parsed.ref_dataset_id == dataset_id:
                raise ValidationFailedError("A referential rule must point at another dataset.")
            # The rule author must be allowed to read the referenced dataset.
            readable_dataset(s, context, parsed.ref_dataset_id)
            ref = reference_target(s, parsed.ref_dataset_id)
            if ref is None:
                raise ConflictError("The referenced dataset has no loaded version yet.")
            rules.check_reference(parsed, column_types, ref.column_types)
        if s.scalar(
            select(QualityRule.id).where(
                QualityRule.dataset_id == dataset_id, QualityRule.name == clean_name
            )
        ):
            raise ConflictError(f"A rule named {clean_name!r} already exists for this dataset.")
        rule = QualityRule(
            id=uuid7(),
            org_id=context.org_id,
            dataset_id=dataset_id,
            name=clean_name,
            rule_type=rule_type,
            config=parsed.model_dump(mode="json", exclude={"rule_type"}),
            severity=severity.value,
            created_by=context.user_id,
        )
        s.add(rule)
        s.flush()  # populate server defaults (timestamps) before returning
        s.refresh(rule)
        _audit(
            s,
            context,
            "quality_rule.created",
            str(dataset_id),
            {"rule_id": str(rule.id), "rule_type": rule_type, "severity": severity.value},
        )
        return rule


def list_rules(
    session_factory: sessionmaker[Session], context: SecurityContext, dataset_id: uuid.UUID
) -> list[QualityRule]:
    with UnitOfWork(session_factory, context.org_id) as uow:
        readable_dataset(uow.session, context, dataset_id)
        return list(
            uow.session.scalars(
                select(QualityRule)
                .where(QualityRule.dataset_id == dataset_id)
                .order_by(QualityRule.created_at, QualityRule.id)
            )
        )


def delete_rule(
    session_factory: sessionmaker[Session],
    context: SecurityContext,
    dataset_id: uuid.UUID,
    rule_id: uuid.UUID,
) -> None:
    require_steward(context, "manage quality rules")
    with UnitOfWork(session_factory, context.org_id) as uow:
        s = uow.session
        editable_dataset(s, context, dataset_id, "manage quality rules")
        rule = s.get(QualityRule, rule_id)
        if rule is None or rule.dataset_id != dataset_id:
            raise NotFoundError("Rule not found.")
        s.delete(rule)
        _audit(s, context, "quality_rule.deleted", str(dataset_id), {"rule_id": str(rule_id)})


def request_assessment(
    session_factory: sessionmaker[Session], context: SecurityContext, dataset_id: uuid.UUID
) -> uuid.UUID:
    require_steward(context, "run quality assessments")
    with UnitOfWork(session_factory, context.org_id) as uow:
        dataset = editable_dataset(uow.session, context, dataset_id, "run quality assessments")
        if dataset.current_version_id is None:
            raise ConflictError("The dataset has no loaded version yet.")
        return enqueue_assessment(
            uow.session, context.org_id, dataset.current_version_id, manual=True
        )


def get_profile(
    session_factory: sessionmaker[Session], context: SecurityContext, dataset_id: uuid.UUID
) -> tuple[uuid.UUID, list[ColumnView]]:
    """Columns of the current version with their profiles; PII values masked when required."""
    with UnitOfWork(session_factory, context.org_id) as uow:
        s = uow.session
        dataset, access = readable_dataset_with_access(s, context, dataset_id)
        if dataset.current_version_id is None:
            raise NotFoundError("The dataset has no loaded version yet.")
        return dataset.current_version_id, column_views(
            s, dataset_id, dataset.current_version_id, access
        )


@dataclass(frozen=True)
class IssueView:
    check_type: str
    severity: str
    column_name: str | None
    rule_id: uuid.UUID | None
    violation_count: int
    message: str
    samples: list[dict[str, Any]]


def latest_report(s: Session, version_id: uuid.UUID) -> QualityReport | None:
    return s.scalars(
        select(QualityReport)
        .where(QualityReport.version_id == version_id)
        .order_by(QualityReport.created_at.desc(), QualityReport.id.desc())
        .limit(1)
    ).one_or_none()


def get_latest_report(
    session_factory: sessionmaker[Session], context: SecurityContext, dataset_id: uuid.UUID
) -> tuple[QualityReport, list[IssueView]]:
    with UnitOfWork(session_factory, context.org_id) as uow:
        s = uow.session
        dataset, access = readable_dataset_with_access(s, context, dataset_id)
        report = (
            latest_report(s, dataset.current_version_id) if dataset.current_version_id else None
        )
        if report is None:
            raise NotFoundError("No quality report yet for the current version.")
        issues = list(
            s.scalars(
                select(QualityIssue)
                .where(QualityIssue.report_id == report.id)
                # Most severe first (alphabetical order would put "info" before "warning").
                .order_by(
                    case(SEVERITY_ORDER, value=QualityIssue.severity),
                    QualityIssue.check_type,
                    QualityIssue.column_name,
                )
            )
        )
        hidden: set[str] = set()
        if not access.can_see_pii:
            hidden = pii_column_names(column_views(s, dataset_id, report.version_id, access))
        return report, [
            IssueView(
                check_type=i.check_type,
                severity=i.severity,
                column_name=i.column_name,
                rule_id=i.rule_id,
                violation_count=i.violation_count,
                message=i.message,
                samples=mask_issue_samples(i.column_name, i.samples, hidden),
            )
            for i in issues
        ]


def certify_dataset(
    session_factory: sessionmaker[Session], context: SecurityContext, dataset_id: uuid.UUID
) -> Dataset:
    """Mark the dataset as trusted. Refused while the latest report has blocking issues."""
    require_steward(context, "certify datasets")
    with UnitOfWork(session_factory, context.org_id) as uow:
        s = uow.session
        dataset = editable_dataset(s, context, dataset_id, "certify datasets")
        report = (
            latest_report(s, dataset.current_version_id) if dataset.current_version_id else None
        )
        if report is None:
            raise ConflictError("The current version has no quality report yet.")
        if not report.passed:
            raise ConflictError(
                f"The latest quality report has {report.blocking_count} blocking issue(s); "
                "resolve them before certifying."
            )
        dataset.certified = True
        _audit(
            s,
            context,
            "dataset.certified",
            str(dataset_id),
            {"version_id": str(dataset.current_version_id), "report_id": str(report.id)},
        )
        return dataset
