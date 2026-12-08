"""Evidence records (D-25): the proof behind every number the platform returns.

An evidence record answers "where did this number come from?" with:

- **inputs**: the intent and tool parameters, plus the exact dataset and
  metric *versions* used;
- **method**: the SQL hash (and the ``query_audit`` row holding the SQL), and
  for tools the function name and code version;
- **outputs**: the named values returned, and a **result hash** over them.

Re-running the same inputs on the same versions must give the same hash; a
different hash means the data or the code changed, and the record says which.

Records are append-only (the app role may only INSERT and SELECT). Each one
adds lineage edges ``dataset_version -> evidence`` and ``metric_version ->
evidence``, so a dataset's lineage shows every result computed from it.

Who may read a record (until Phase 6 adds shared runs and reports): its
author and organisation admins, and only while they can still read every
dataset it used. A record may hold values the author was allowed to see
(stewards see unmasked PII), so it is not shared more widely.
"""

from __future__ import annotations

import hashlib
import json
import uuid
from dataclasses import dataclass
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

import insight_engine
from insight_engine.catalog.access import visible_datasets_clause
from insight_engine.catalog.lineage import add_lineage_edge
from insight_engine.core.errors import NotFoundError
from insight_engine.core.ids import uuid7
from insight_engine.domain.enums import EvidenceKind, LineageNodeType, OrgRole
from insight_engine.iam.context import SecurityContext
from insight_engine.persistence.models import (
    Dataset,
    DatasetVersion,
    DataSource,
    EvidenceRecord,
    Metric,
    MetricVersion,
    QueryAudit,
)
from insight_engine.persistence.unit_of_work import UnitOfWork

CODE_VERSION = insight_engine.__version__
USED_BY = "used_by"


def canonical_json(value: Any) -> str:
    """Stable JSON text: sorted keys, no whitespace, dates and decimals as strings."""
    return json.dumps(value, sort_keys=True, separators=(",", ":"), default=str)


def jsonable(value: Any) -> Any:
    return json.loads(canonical_json(value))


def result_hash(outputs: Any) -> str:
    return hashlib.sha256(canonical_json(outputs).encode()).hexdigest()


@dataclass(frozen=True)
class NewEvidence:
    kind: EvidenceKind
    name: str
    inputs: dict[str, Any]
    method: dict[str, Any]
    outputs: dict[str, Any]
    dataset_version_ids: tuple[uuid.UUID, ...]
    metric_version_ids: tuple[uuid.UUID, ...]
    query_audit_id: uuid.UUID | None = None
    run_id: uuid.UUID | None = None
    context: dict[str, Any] | None = None


def record(
    session_factory: sessionmaker[Session], context: SecurityContext, evidence: NewEvidence
) -> EvidenceRecord:
    """Write one record and its lineage edges in one transaction."""
    outputs = jsonable(evidence.outputs)
    with UnitOfWork(session_factory, context.org_id) as uow:
        s = uow.session
        row = EvidenceRecord(
            id=uuid7(),
            org_id=context.org_id,
            user_id=context.user_id,
            kind=evidence.kind.value,
            name=evidence.name,
            query_audit_id=evidence.query_audit_id,
            inputs=jsonable(evidence.inputs),
            method=jsonable(evidence.method),
            outputs=outputs,
            result_hash=result_hash(outputs),
            dataset_version_ids=list(evidence.dataset_version_ids),
            metric_version_ids=list(evidence.metric_version_ids),
            run_id=evidence.run_id,
            context=jsonable(evidence.context or {}),
        )
        s.add(row)
        s.flush()
        target = (LineageNodeType.EVIDENCE, row.id)
        for version_id in evidence.dataset_version_ids:
            add_lineage_edge(
                s, context.org_id, (LineageNodeType.DATASET_VERSION, version_id), target, USED_BY
            )
        for version_id in evidence.metric_version_ids:
            add_lineage_edge(
                s, context.org_id, (LineageNodeType.METRIC_VERSION, version_id), target, USED_BY
            )
        s.refresh(row)
        return row


def _readable(s: Session, context: SecurityContext, evidence_id: uuid.UUID) -> EvidenceRecord:
    row = s.get(EvidenceRecord, evidence_id)  # RLS: other organisations' rows do not exist
    if row is None or (row.user_id != context.user_id and context.role is not OrgRole.ORG_ADMIN):
        raise NotFoundError("Evidence not found.")
    if row.dataset_version_ids:
        readable = s.scalar(
            select(DatasetVersion.id)
            .join(Dataset, Dataset.id == DatasetVersion.dataset_id)
            .where(DatasetVersion.id.in_(row.dataset_version_ids))
            .where(~visible_datasets_clause(context))
            .limit(1)
        )
        if readable is not None:  # at least one dataset is hidden from this user now
            raise NotFoundError("Evidence not found.")
    return row


def get(
    session_factory: sessionmaker[Session], context: SecurityContext, evidence_id: uuid.UUID
) -> tuple[EvidenceRecord, QueryAudit | None]:
    """A record and the query behind it (SQL text and parameters), if any."""
    with UnitOfWork(session_factory, context.org_id) as uow:
        s = uow.session
        row = _readable(s, context, evidence_id)
        audit = s.get(QueryAudit, row.query_audit_id) if row.query_audit_id else None
        return row, audit


@dataclass(frozen=True)
class Node:
    type: str
    id: uuid.UUID
    label: str


@dataclass(frozen=True)
class Link:
    from_type: str
    from_id: uuid.UUID
    to_type: str
    to_id: uuid.UUID
    relation: str


@dataclass(frozen=True)
class EvidenceLineage:
    nodes: list[Node]
    edges: list[Link]


def lineage(
    session_factory: sessionmaker[Session], context: SecurityContext, evidence_id: uuid.UUID
) -> EvidenceLineage:
    """Everything upstream of a record: metric versions, dataset versions and their sources."""
    with UnitOfWork(session_factory, context.org_id) as uow:
        s = uow.session
        row = _readable(s, context, evidence_id)
        ev = LineageNodeType.EVIDENCE.value
        nodes = [Node(ev, row.id, f"{row.kind} {row.name}")]
        edges: list[Link] = []
        versions = s.execute(
            select(DatasetVersion, Dataset, DataSource)
            .join(Dataset, Dataset.id == DatasetVersion.dataset_id)
            .join(DataSource, DataSource.id == Dataset.source_id)
            .where(DatasetVersion.id.in_(row.dataset_version_ids))
            .order_by(Dataset.name, DatasetVersion.version_no)
        ).all()
        dv, ds = LineageNodeType.DATASET_VERSION.value, LineageNodeType.DATA_SOURCE.value
        sources_seen: set[uuid.UUID] = set()
        for version, dataset, source in versions:
            nodes.append(Node(dv, version.id, f"{dataset.name} version {version.version_no}"))
            edges.append(Link(dv, version.id, ev, row.id, USED_BY))
            if source.id not in sources_seen:
                sources_seen.add(source.id)
                nodes.append(Node(ds, source.id, f"{source.name} ({source.kind})"))
            edges.append(Link(ds, source.id, dv, version.id, "loaded_into"))
        mv = LineageNodeType.METRIC_VERSION.value
        for metric_version, metric in s.execute(
            select(MetricVersion, Metric)
            .join(Metric, Metric.id == MetricVersion.metric_id)
            .where(MetricVersion.id.in_(row.metric_version_ids))
            .order_by(Metric.name)
        ):
            nodes.append(
                Node(mv, metric_version.id, f"{metric.name} version {metric_version.version_no}")
            )
            edges.append(Link(mv, metric_version.id, ev, row.id, USED_BY))
        return EvidenceLineage(nodes, edges)


def list_recent(
    session_factory: sessionmaker[Session], context: SecurityContext, limit: int = 50
) -> list[EvidenceRecord]:
    """The caller's own most recent records."""
    with UnitOfWork(session_factory, context.org_id) as uow:
        return list(
            uow.session.scalars(
                select(EvidenceRecord)
                .where(EvidenceRecord.user_id == context.user_id)
                .order_by(EvidenceRecord.id.desc())
                .limit(limit)
            )
        )
