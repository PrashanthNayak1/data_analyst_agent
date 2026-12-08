"""Data Quality node (agent architecture §4.3): deterministic, no LLM.

Given the dataset versions an answer used, report the caveats a reader must
see next to the number: blocking and warning issues from each version's
latest quality report, a version that was never assessed, and whether the
dataset is certified.

Phase 4 uses the version-level report. Profiling the exact slice a question
analyses (time range x filters) comes with the planner in Phase 6.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from typing import Literal

from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from insight_engine.iam.context import SecurityContext
from insight_engine.persistence.models import Dataset, DatasetVersion, QualityIssue
from insight_engine.persistence.unit_of_work import UnitOfWork
from insight_engine.quality.service import latest_report

MAX_CAVEATS_PER_VERSION = 5


@dataclass(frozen=True)
class Caveat:
    dataset: str
    version_no: int
    severity: Literal["blocking", "warning", "info"]
    message: str


@dataclass(frozen=True)
class QualityAssessment:
    caveats: list[Caveat]
    has_blocking: bool
    all_certified: bool
    lowest_score: float | None


class QualityNode:
    def __init__(self, session_factory: sessionmaker[Session]) -> None:
        self._session_factory = session_factory

    def assess(
        self, context: SecurityContext, version_ids: tuple[uuid.UUID, ...] | list[uuid.UUID]
    ) -> QualityAssessment:
        caveats: list[Caveat] = []
        certified: list[bool] = []
        scores: list[float] = []
        with UnitOfWork(self._session_factory, context.org_id) as uow:
            s = uow.session
            rows = s.execute(
                select(DatasetVersion, Dataset)
                .join(Dataset, Dataset.id == DatasetVersion.dataset_id)
                .where(DatasetVersion.id.in_(list(version_ids)))
                .order_by(Dataset.name)
            ).all()
            for version, dataset in rows:
                certified.append(dataset.certified)
                report = latest_report(s, version.id)
                if report is None:
                    caveats.append(
                        Caveat(
                            dataset.name,
                            version.version_no,
                            "warning",
                            "This data has not been quality-checked yet.",
                        )
                    )
                    continue
                scores.append(report.score)
                issues = s.scalars(
                    select(QualityIssue)
                    .where(
                        QualityIssue.report_id == report.id,
                        QualityIssue.severity.in_(("blocking", "warning")),
                    )
                    .order_by(QualityIssue.severity, QualityIssue.violation_count.desc())
                    .limit(MAX_CAVEATS_PER_VERSION)
                )
                caveats.extend(
                    Caveat(dataset.name, version.version_no, i.severity, i.message)  # type: ignore[arg-type]
                    for i in issues
                )
        return QualityAssessment(
            caveats=caveats,
            has_blocking=any(c.severity == "blocking" for c in caveats),
            all_certified=bool(certified) and all(certified),
            lowest_score=min(scores) if scores else None,
        )
