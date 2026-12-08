"""Lineage graph (FR-CAT-05) and data-source health (FR-CAT-07).

Lineage is a set of typed edges ``(from) --relation--> (to)``. Phase 3a records:

- ``data_source --loaded_into--> dataset_version`` (ingestion);
- ``dataset_version --assessed_by--> quality_report`` (quality assessment).

Later phases add metric versions, evidence, analysis runs and reports, so a
claim in a report can be traced back to the file it came from.

Edges are written by the jobs that create the nodes, in the same transaction,
and are idempotent: a retried job does not duplicate them.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from datetime import UTC, datetime

from sqlalchemy import or_, select, tuple_
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.orm import Session

from insight_engine.core.errors import InsightError
from insight_engine.core.ids import uuid7
from insight_engine.domain.enums import LineageNodeType, SourceHealth
from insight_engine.persistence.models import DataSource, LineageEdge

MAX_ERROR_LENGTH = 1000
MAX_LINEAGE_EDGES = 500


def add_lineage_edge(
    s: Session,
    org_id: uuid.UUID,
    source: tuple[LineageNodeType, uuid.UUID],
    target: tuple[LineageNodeType, uuid.UUID],
    relation: str,
) -> None:
    """Record one edge; recording the same edge twice is a no-op (job retries)."""
    s.execute(
        insert(LineageEdge)
        .values(
            id=uuid7(),
            org_id=org_id,
            from_type=source[0].value,
            from_id=source[1],
            to_type=target[0].value,
            to_id=target[1],
            relation=relation,
        )
        .on_conflict_do_nothing()
    )


@dataclass(frozen=True)
class Edge:
    from_type: str
    from_id: uuid.UUID
    to_type: str
    to_id: uuid.UUID
    relation: str


def edges_around(s: Session, nodes: list[tuple[LineageNodeType, uuid.UUID]]) -> list[Edge]:
    """All edges that start or end at one of ``nodes`` (one hop in both directions)."""
    if not nodes:
        return []
    keys = [(t.value, i) for t, i in nodes]
    rows = s.scalars(
        select(LineageEdge)
        .where(
            or_(
                tuple_(LineageEdge.from_type, LineageEdge.from_id).in_(keys),
                tuple_(LineageEdge.to_type, LineageEdge.to_id).in_(keys),
            )
        )
        .order_by(LineageEdge.created_at, LineageEdge.id)
        .limit(MAX_LINEAGE_EDGES)
    )
    return [Edge(e.from_type, e.from_id, e.to_type, e.to_id, e.relation) for e in rows]


# ----------------------------------------------------------------------------- source health


def record_source_success(s: Session, source_id: uuid.UUID) -> None:
    source = s.get(DataSource, source_id)
    if source is None:  # pragma: no cover - the dataset's foreign key guarantees it exists
        return
    source.health_status = SourceHealth.HEALTHY.value
    source.last_success_at = datetime.now(UTC)
    source.failure_count = 0


def record_source_failure(s: Session, source_id: uuid.UUID, error: BaseException) -> None:
    """Count a failed load. Only the public message is kept: internals stay in the logs."""
    source = s.get(DataSource, source_id)
    if source is None:  # pragma: no cover
        return
    message = (
        error.public_message if isinstance(error, InsightError) else "Unexpected internal error."
    )
    source.health_status = SourceHealth.FAILING.value
    source.last_failure_at = datetime.now(UTC)
    source.failure_count += 1
    source.last_error = message[:MAX_ERROR_LENGTH]
