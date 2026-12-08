"""Profiling, quality reports, validation rules and certification endpoints."""

from __future__ import annotations

import uuid
from datetime import datetime
from typing import Any

from fastapi import APIRouter, Response, status
from pydantic import BaseModel, Field

from insight_engine.api.dependencies import SecurityContextDep, SessionFactoryDep
from insight_engine.domain.enums import QualityRuleType, QualitySeverity
from insight_engine.quality import service

router = APIRouter(prefix="/api/v1/datasets/{dataset_id}", tags=["quality"])


class ProfileOut(BaseModel):
    row_count: int
    null_count: int
    distinct_count: int
    min_value: str | None
    max_value: str | None
    mean: float | None
    median: float | None
    stddev: float | None
    top_values: list[dict[str, Any]]
    histogram: list[dict[str, Any]] | None
    outliers: dict[str, Any] | None
    details: dict[str, Any]


class ColumnProfileOut(BaseModel):
    name: str
    source_name: str
    physical_type: str
    semantic_type: str | None  # the steward's override, else the detected type
    detected_semantic_type: str | None
    description: str | None
    classification: str
    classification_reviewed: bool
    pii_suggestion: dict[str, Any] | None
    masked: bool  # true when PII values in the profile were hidden from you
    profile: ProfileOut | None  # None until the assessment job has run


class ProfileResponse(BaseModel):
    version_id: uuid.UUID
    columns: list[ColumnProfileOut]


class IssueOut(BaseModel):
    check_type: str
    severity: str
    column_name: str | None
    rule_id: uuid.UUID | None
    violation_count: int
    message: str
    samples: list[dict[str, Any]]


class ReportOut(BaseModel):
    id: uuid.UUID
    version_id: uuid.UUID
    score: float
    passed: bool
    blocking_count: int
    warning_count: int
    info_count: int
    summary: dict[str, Any]
    created_at: datetime
    issues: list[IssueOut]


class RuleIn(BaseModel):
    name: str = Field(min_length=1, max_length=100)
    rule_type: QualityRuleType
    config: dict[str, Any]
    severity: QualitySeverity = QualitySeverity.WARNING


class RuleOut(BaseModel):
    id: uuid.UUID
    name: str
    rule_type: str
    config: dict[str, Any]
    severity: str
    enabled: bool
    created_at: datetime


class JobAccepted(BaseModel):
    job_id: uuid.UUID


class CertifiedOut(BaseModel):
    dataset_id: uuid.UUID
    certified: bool


@router.get("/profile", response_model=ProfileResponse)
def get_profile(
    dataset_id: uuid.UUID, context: SecurityContextDep, session_factory: SessionFactoryDep
) -> ProfileResponse:
    version_id, columns = service.get_profile(session_factory, context, dataset_id)
    return ProfileResponse(
        version_id=version_id,
        columns=[
            ColumnProfileOut(
                name=c.name,
                source_name=c.source_name,
                physical_type=c.physical_type,
                semantic_type=c.semantic_type,
                detected_semantic_type=c.detected_semantic_type,
                description=c.description,
                classification=c.classification.value,
                classification_reviewed=c.classification_reviewed,
                pii_suggestion=c.pii_suggestion,
                masked=c.masked,
                profile=ProfileOut.model_validate(c.profile) if c.profile is not None else None,
            )
            for c in columns
        ],
    )


@router.get("/quality-report", response_model=ReportOut)
def get_quality_report(
    dataset_id: uuid.UUID, context: SecurityContextDep, session_factory: SessionFactoryDep
) -> ReportOut:
    report, issues = service.get_latest_report(session_factory, context, dataset_id)
    return ReportOut(
        id=report.id,
        version_id=report.version_id,
        score=report.score,
        passed=report.passed,
        blocking_count=report.blocking_count,
        warning_count=report.warning_count,
        info_count=report.info_count,
        summary=report.summary,
        created_at=report.created_at,
        issues=[IssueOut.model_validate(i, from_attributes=True) for i in issues],
    )


@router.post("/quality-report", response_model=JobAccepted, status_code=status.HTTP_202_ACCEPTED)
def rerun_quality_report(
    dataset_id: uuid.UUID,
    response: Response,
    context: SecurityContextDep,
    session_factory: SessionFactoryDep,
) -> JobAccepted:
    job_id = service.request_assessment(session_factory, context, dataset_id)
    response.headers["Location"] = f"/api/v1/jobs/{job_id}"
    return JobAccepted(job_id=job_id)


@router.get("/quality-rules", response_model=list[RuleOut])
def list_rules(
    dataset_id: uuid.UUID, context: SecurityContextDep, session_factory: SessionFactoryDep
) -> list[RuleOut]:
    return [
        RuleOut.model_validate(r, from_attributes=True)
        for r in service.list_rules(session_factory, context, dataset_id)
    ]


@router.post("/quality-rules", response_model=RuleOut, status_code=status.HTTP_201_CREATED)
def create_rule(
    dataset_id: uuid.UUID,
    body: RuleIn,
    context: SecurityContextDep,
    session_factory: SessionFactoryDep,
) -> RuleOut:
    rule = service.create_rule(
        session_factory,
        context,
        dataset_id,
        name=body.name,
        rule_type=body.rule_type.value,
        config=body.config,
        severity=body.severity,
    )
    return RuleOut.model_validate(rule, from_attributes=True)


@router.delete("/quality-rules/{rule_id}", status_code=status.HTTP_204_NO_CONTENT)
def delete_rule(
    dataset_id: uuid.UUID,
    rule_id: uuid.UUID,
    context: SecurityContextDep,
    session_factory: SessionFactoryDep,
) -> Response:
    service.delete_rule(session_factory, context, dataset_id, rule_id)
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.post("/certify", response_model=CertifiedOut)
def certify(
    dataset_id: uuid.UUID, context: SecurityContextDep, session_factory: SessionFactoryDep
) -> CertifiedOut:
    dataset = service.certify_dataset(session_factory, context, dataset_id)
    return CertifiedOut(dataset_id=dataset.id, certified=dataset.certified)
