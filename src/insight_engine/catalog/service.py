"""Catalog use cases: search, metadata curation, permissions, lineage, source health.

Every function takes the caller's ``SecurityContext`` and opens one unit of
work for that organisation, so row-level security scopes it to the tenant;
the dataset ACL (``catalog.access``) then narrows it to permitted datasets.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from sqlalchemy import (
    Float,
    case,
    cast,
    exists,
    func,
    literal,
    literal_column,
    or_,
    select,
)
from sqlalchemy.orm import Session, sessionmaker

from insight_engine.catalog.access import (
    DatasetAccess,
    editable_dataset,
    readable_dataset,
    readable_dataset_with_access,
    require_steward,
    visible_datasets_clause,
)
from insight_engine.catalog.lineage import Edge, edges_around
from insight_engine.core.errors import (
    ConflictError,
    NotFoundError,
    PermissionDeniedError,
    ValidationFailedError,
)
from insight_engine.core.ids import uuid7
from insight_engine.domain.enums import (
    ColumnClassification,
    DatasetPermissionLevel,
    LineageNodeType,
    OrgRole,
)
from insight_engine.iam.context import SecurityContext
from insight_engine.persistence.models import (
    AuditEvent,
    ColumnAnnotation,
    Dataset,
    DatasetColumn,
    DatasetPermission,
    DatasetVersion,
    DataSource,
    Membership,
    QualityReport,
    User,
)
from insight_engine.persistence.unit_of_work import UnitOfWork

MAX_QUERY = 200
MAX_LIMIT = 100
MAX_DESCRIPTION = 5000
MAX_TAGS = 20
MAX_TAG = 50
FUZZY_THRESHOLD = 0.4  # pg_trgm word_similarity: tolerates a typo or two in a name
SEMANTIC_TYPES = frozenset(
    {
        "identifier",
        "category",
        "free_text",
        "currency",
        "percentage",
        "email",
        "phone",
        "person_name",
        "address",
        "postal_code",
        "country",
        "url",
    }
)


def _audit(
    s: Session,
    context: SecurityContext,
    action: str,
    dataset_id: uuid.UUID,
    details: dict[str, Any],
) -> None:
    s.add(
        AuditEvent(
            id=uuid7(),
            org_id=context.org_id,
            actor_user_id=context.user_id,
            action=action,
            target_type="dataset",
            target_id=str(dataset_id),
            details=details,
        )
    )


# ----------------------------------------------------------------------------- search


@dataclass(frozen=True)
class CatalogEntry:
    id: uuid.UUID
    name: str
    description: str | None
    tags: list[str]
    classification: str
    certified: bool
    owner_user_id: uuid.UUID | None
    owner_name: str | None
    source_name: str
    current_version_no: int | None
    row_count: int | None
    last_loaded_at: datetime | None  # freshness
    quality_score: float | None
    quality_passed: bool | None
    matched_on: list[str]
    rank: float


def _like_pattern(text: str) -> str:
    escaped = text.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
    return f"%{escaped}%"


def search_catalog(
    session_factory: sessionmaker[Session],
    context: SecurityContext,
    *,
    query: str | None = None,
    tag: str | None = None,
    certified: bool | None = None,
    limit: int = 50,
    offset: int = 0,
) -> list[CatalogEntry]:
    """Find datasets by name, description, tag or column name (FR-CAT-01).

    Matching combines three PostgreSQL techniques:

    - ``ILIKE`` substring matches on name, description, tags and column names;
    - **trigram similarity** (``pg_trgm.word_similarity``) on the name, so a typo
      such as "custmer" still finds "customers";
    - **full-text search** on the description, so "orders shipped" matches
      "Shipping status of every order" (stemming).

    Results are ranked: exact name, then name matches, then the rest.
    """
    q = (query or "").strip()
    if len(q) > MAX_QUERY:
        raise ValidationFailedError(f"Search text is limited to {MAX_QUERY} characters.")
    if not 1 <= limit <= MAX_LIMIT or offset < 0:
        raise ValidationFailedError(f"limit must be 1-{MAX_LIMIT} and offset non-negative.")

    current = DatasetVersion  # the dataset's current version (outer join below)
    latest_report = (
        select(QualityReport.score, QualityReport.passed)
        .where(QualityReport.version_id == Dataset.current_version_id)
        .order_by(QualityReport.created_at.desc(), QualityReport.id.desc())
        .limit(1)
        .correlate(Dataset)
        .lateral("latest_report")
    )
    stmt = (
        select(
            Dataset,
            DataSource.name.label("source_name"),
            User.display_name,
            User.email,
            current.version_no,
            current.row_count,
            current.created_at.label("loaded_at"),
            latest_report.c.score,
            latest_report.c.passed,
        )
        .join(DataSource, DataSource.id == Dataset.source_id)
        .outerjoin(User, User.id == Dataset.owner_user_id)
        .outerjoin(current, current.id == Dataset.current_version_id)
        .outerjoin(latest_report, literal(True))
        .where(visible_datasets_clause(context))
    )
    if tag:
        stmt = stmt.where(literal(tag.strip().lower()) == func.any(Dataset.tags))
    if certified is not None:
        stmt = stmt.where(Dataset.certified.is_(certified))

    if q:
        pattern = _like_pattern(q)
        name_hit = Dataset.name.ilike(pattern, escape="\\")
        description_hit = or_(
            Dataset.description.ilike(pattern, escape="\\"),
            func.to_tsvector("english", func.coalesce(Dataset.description, "")).op("@@")(
                func.websearch_to_tsquery("english", q)
            ),
        )
        tag_hit = exists(
            select(1)
            .select_from(func.unnest(Dataset.tags).alias("t"))
            .where(literal_column("t").ilike(pattern, escape="\\"))
        )
        column_hit = exists().where(
            DatasetColumn.version_id == Dataset.current_version_id,
            or_(
                DatasetColumn.name.ilike(pattern, escape="\\"),
                DatasetColumn.source_name.ilike(pattern, escape="\\"),
            ),
        )
        similarity = func.word_similarity(q, Dataset.name)
        fuzzy_hit = similarity >= FUZZY_THRESHOLD
        rank = (
            case((func.lower(Dataset.name) == q.lower(), 3.0), else_=0.0)
            + case((name_hit, 2.0), else_=0.0)
            + cast(similarity, Float)
            + case((or_(description_hit, tag_hit, column_hit), 0.5), else_=0.0)
        )
        stmt = stmt.add_columns(
            name_hit.label("m_name"),
            fuzzy_hit.label("m_fuzzy"),
            description_hit.label("m_description"),
            tag_hit.label("m_tag"),
            column_hit.label("m_column"),
            rank.label("rank"),
        ).where(or_(name_hit, fuzzy_hit, description_hit, tag_hit, column_hit))
        stmt = stmt.order_by(rank.desc(), Dataset.name)
    else:
        stmt = stmt.order_by(Dataset.name)
    stmt = stmt.limit(limit).offset(offset)

    with UnitOfWork(session_factory, context.org_id) as uow:
        rows = uow.session.execute(stmt).all()
        entries = []
        for row in rows:
            d: Dataset = row[0]
            matched: list[str] = []
            if q:
                labels = ("name", "name (similar)", "description", "tag", "column")
                flags = (row.m_name, row.m_fuzzy, row.m_description, row.m_tag, row.m_column)
                matched = [label for label, hit in zip(labels, flags, strict=True) if hit]
            entries.append(
                CatalogEntry(
                    id=d.id,
                    name=d.name,
                    description=d.description,
                    tags=list(d.tags),
                    classification=d.classification,
                    certified=d.certified,
                    owner_user_id=d.owner_user_id,
                    owner_name=row.display_name or row.email,
                    source_name=row.source_name,
                    current_version_no=row.version_no,
                    row_count=row.row_count,
                    last_loaded_at=row.loaded_at,
                    quality_score=row.score,
                    quality_passed=row.passed,
                    matched_on=matched,
                    rank=float(row.rank) if q else 0.0,
                )
            )
        return entries


# ----------------------------------------------------------------------------- metadata


def _clean_tags(tags: list[str]) -> list[str]:
    cleaned: list[str] = []
    for raw in tags:
        tag = raw.strip().lower()
        if not 1 <= len(tag) <= MAX_TAG:
            raise ValidationFailedError(f"Tags must be 1-{MAX_TAG} characters.")
        if tag not in cleaned:
            cleaned.append(tag)
    if len(cleaned) > MAX_TAGS:
        raise ValidationFailedError(f"A dataset can have at most {MAX_TAGS} tags.")
    return cleaned


def _require_member(s: Session, user_id: uuid.UUID) -> None:
    if s.scalar(select(Membership.id).where(Membership.user_id == user_id)) is None:
        raise ValidationFailedError("The user is not a member of this organisation.")


def update_dataset(
    session_factory: sessionmaker[Session],
    context: SecurityContext,
    dataset_id: uuid.UUID,
    changes: dict[str, Any],
) -> Dataset:
    """Change description, tags, owner or classification. Only the keys given change."""
    require_steward(context, "edit dataset metadata")
    allowed = {"description", "tags", "owner_user_id", "classification"}
    unknown = set(changes) - allowed
    if unknown:
        raise ValidationFailedError(f"Unknown fields: {', '.join(sorted(unknown))}.")
    with UnitOfWork(session_factory, context.org_id) as uow:
        s = uow.session
        dataset = editable_dataset(s, context, dataset_id, "edit metadata")
        if "description" in changes:
            description = (changes["description"] or "").strip() or None
            if description is not None and len(description) > MAX_DESCRIPTION:
                raise ValidationFailedError(
                    f"Descriptions are limited to {MAX_DESCRIPTION} characters."
                )
            dataset.description = description
        if "tags" in changes:
            dataset.tags = _clean_tags(list(changes["tags"] or []))
        if "owner_user_id" in changes:
            owner = changes["owner_user_id"]
            if owner is not None:
                _require_member(s, owner)
            dataset.owner_user_id = owner
        if "classification" in changes:
            dataset.classification = ColumnClassification(changes["classification"]).value
        _audit(
            s,
            context,
            "dataset.metadata_updated",
            dataset_id,
            {"fields": sorted(changes)},
        )
        s.flush()
        s.refresh(dataset)
        return dataset


def annotate_column(
    session_factory: sessionmaker[Session],
    context: SecurityContext,
    dataset_id: uuid.UUID,
    column_name: str,
    changes: dict[str, Any],
) -> ColumnAnnotation:
    """Set a column's description, semantic type override or classification.

    A value of ``None`` clears the field (for classification: back to "not
    reviewed", so detector suggestions apply again).
    """
    require_steward(context, "classify columns")
    allowed = {"description", "semantic_type", "classification"}
    unknown = set(changes) - allowed
    if unknown:
        raise ValidationFailedError(f"Unknown fields: {', '.join(sorted(unknown))}.")
    with UnitOfWork(session_factory, context.org_id) as uow:
        s = uow.session
        dataset = editable_dataset(s, context, dataset_id, "classify columns")
        if dataset.current_version_id is None or (
            s.scalar(
                select(DatasetColumn.id).where(
                    DatasetColumn.version_id == dataset.current_version_id,
                    DatasetColumn.name == column_name,
                )
            )
            is None
        ):
            raise NotFoundError(f"Column {column_name!r} not found in the current version.")
        note = s.scalars(
            select(ColumnAnnotation).where(
                ColumnAnnotation.dataset_id == dataset_id,
                ColumnAnnotation.column_name == column_name,
            )
        ).one_or_none()
        if note is None:
            note = ColumnAnnotation(
                id=uuid7(), org_id=context.org_id, dataset_id=dataset_id, column_name=column_name
            )
            s.add(note)
        before = note.classification
        if "description" in changes:
            text = (changes["description"] or "").strip() or None
            if text is not None and len(text) > MAX_DESCRIPTION:
                raise ValidationFailedError(
                    f"Descriptions are limited to {MAX_DESCRIPTION} characters."
                )
            note.description = text
        if "semantic_type" in changes:
            semantic = changes["semantic_type"]
            if semantic is not None and semantic not in SEMANTIC_TYPES:
                raise ValidationFailedError(
                    f"Unknown semantic type {semantic!r}; "
                    f"use one of {', '.join(sorted(SEMANTIC_TYPES))}."
                )
            note.semantic_type = semantic
        if "classification" in changes:
            value = changes["classification"]
            note.classification = ColumnClassification(value).value if value is not None else None
        note.updated_by = context.user_id
        _audit(
            s,
            context,
            "column.annotated",
            dataset_id,
            {
                "column": column_name,
                "fields": sorted(changes),
                # Classification changes are security-relevant: keep before and after.
                **(
                    {"classification": {"from": before, "to": note.classification}}
                    if "classification" in changes
                    else {}
                ),
            },
        )
        s.flush()
        s.refresh(note)
        return note


# ----------------------------------------------------------------------------- permissions


@dataclass(frozen=True)
class Grant:
    user_id: uuid.UUID
    email: str
    display_name: str | None
    level: str
    granted_by: uuid.UUID | None
    updated_at: datetime


def _manageable(s: Session, context: SecurityContext, dataset_id: uuid.UUID) -> DatasetAccess:
    _, access = readable_dataset_with_access(s, context, dataset_id)
    if not access.can_manage_grants:
        raise PermissionDeniedError("You cannot manage access to this dataset.")
    return access


def _grants(s: Session, dataset_id: uuid.UUID) -> list[Grant]:
    rows = s.execute(
        select(DatasetPermission, User.email, User.display_name)
        .join(User, User.id == DatasetPermission.user_id)
        .where(DatasetPermission.dataset_id == dataset_id)
        .order_by(User.email)
    ).all()
    return [
        Grant(p.user_id, str(email), name, p.level, p.granted_by, p.updated_at)
        for p, email, name in rows
    ]


def list_grants(
    session_factory: sessionmaker[Session], context: SecurityContext, dataset_id: uuid.UUID
) -> list[Grant]:
    with UnitOfWork(session_factory, context.org_id) as uow:
        _manageable(uow.session, context, dataset_id)
        return _grants(uow.session, dataset_id)


def set_grant(
    session_factory: sessionmaker[Session],
    context: SecurityContext,
    dataset_id: uuid.UUID,
    user_id: uuid.UUID,
    level: DatasetPermissionLevel,
) -> list[Grant]:
    """Grant or change a user's access. The first grant makes the dataset restricted.

    When a non-admin restricts a dataset, they are made its owner in the same
    transaction, so they cannot lock themselves out by accident.
    """
    with UnitOfWork(session_factory, context.org_id) as uow:
        s = uow.session
        access = _manageable(s, context, dataset_id)
        _require_member(s, user_id)
        restricting = not access.restricted
        non_admin = context.role is not OrgRole.ORG_ADMIN
        if (
            restricting
            and non_admin
            and user_id == context.user_id
            and level is not DatasetPermissionLevel.OWNER
        ):
            raise ConflictError(
                "Restricting this dataset with a lower grant for yourself would lock you out; "
                "grant yourself owner, or grant someone else first."
            )
        existing = s.scalars(
            select(DatasetPermission).where(
                DatasetPermission.dataset_id == dataset_id, DatasetPermission.user_id == user_id
            )
        ).one_or_none()
        demoting_owner = (
            existing is not None
            and existing.level == DatasetPermissionLevel.OWNER.value
            and level is not DatasetPermissionLevel.OWNER
        )
        if demoting_owner:
            _ensure_another_owner(s, dataset_id, user_id)
        if existing is None:
            s.add(
                DatasetPermission(
                    id=uuid7(),
                    org_id=context.org_id,
                    dataset_id=dataset_id,
                    user_id=user_id,
                    level=level.value,
                    granted_by=context.user_id,
                )
            )
        else:
            existing.level = level.value
            existing.granted_by = context.user_id
        if restricting and non_admin and context.user_id != user_id:
            s.add(
                DatasetPermission(
                    id=uuid7(),
                    org_id=context.org_id,
                    dataset_id=dataset_id,
                    user_id=context.user_id,
                    level=DatasetPermissionLevel.OWNER.value,
                    granted_by=context.user_id,
                )
            )
        _audit(
            s,
            context,
            "dataset.access_granted",
            dataset_id,
            {"user_id": str(user_id), "level": level.value},
        )
        s.flush()
        return _grants(s, dataset_id)


def _ensure_another_owner(s: Session, dataset_id: uuid.UUID, leaving: uuid.UUID) -> None:
    others = s.scalar(
        select(func.count()).where(
            DatasetPermission.dataset_id == dataset_id,
            DatasetPermission.level == DatasetPermissionLevel.OWNER.value,
            DatasetPermission.user_id != leaving,
        )
    )
    remaining = s.scalar(
        select(func.count()).where(
            DatasetPermission.dataset_id == dataset_id, DatasetPermission.user_id != leaving
        )
    )
    if not others and remaining:
        raise ConflictError(
            "A restricted dataset needs at least one owner; make someone else owner first."
        )


def revoke_grant(
    session_factory: sessionmaker[Session],
    context: SecurityContext,
    dataset_id: uuid.UUID,
    user_id: uuid.UUID,
) -> list[Grant]:
    """Remove a grant. Removing the last grant makes the dataset visible org-wide again."""
    with UnitOfWork(session_factory, context.org_id) as uow:
        s = uow.session
        _manageable(s, context, dataset_id)
        grant = s.scalars(
            select(DatasetPermission).where(
                DatasetPermission.dataset_id == dataset_id, DatasetPermission.user_id == user_id
            )
        ).one_or_none()
        if grant is None:
            raise NotFoundError("That user has no grant on this dataset.")
        if grant.level == DatasetPermissionLevel.OWNER.value:
            _ensure_another_owner(s, dataset_id, user_id)
        s.delete(grant)
        s.flush()
        remaining = _grants(s, dataset_id)
        _audit(
            s,
            context,
            "dataset.access_revoked",
            dataset_id,
            {"user_id": str(user_id), "now_org_wide": not remaining},
        )
        return remaining


# ----------------------------------------------------------------------------- lineage


@dataclass(frozen=True)
class LineageNode:
    type: str
    id: uuid.UUID
    label: str


@dataclass(frozen=True)
class DatasetLineage:
    nodes: list[LineageNode]
    edges: list[Edge]


def dataset_lineage(
    session_factory: sessionmaker[Session], context: SecurityContext, dataset_id: uuid.UUID
) -> DatasetLineage:
    """Where every version of a dataset came from and what was derived from it."""
    with UnitOfWork(session_factory, context.org_id) as uow:
        s = uow.session
        readable_dataset(s, context, dataset_id)
        versions = s.scalars(
            select(DatasetVersion).where(DatasetVersion.dataset_id == dataset_id)
        ).all()
        edges = edges_around(s, [(LineageNodeType.DATASET_VERSION, v.id) for v in versions])
        labels: dict[tuple[str, uuid.UUID], str] = {
            (LineageNodeType.DATASET_VERSION.value, v.id): f"version {v.version_no} ({v.status})"
            for v in versions
        }
        ids_by_type: dict[str, set[uuid.UUID]] = {}
        for e in edges:
            ids_by_type.setdefault(e.from_type, set()).add(e.from_id)
            ids_by_type.setdefault(e.to_type, set()).add(e.to_id)
        source_ids = ids_by_type.get(LineageNodeType.DATA_SOURCE.value, set())
        for src in s.scalars(select(DataSource).where(DataSource.id.in_(source_ids))):
            labels[(LineageNodeType.DATA_SOURCE.value, src.id)] = f"{src.name} ({src.kind})"
        report_ids = ids_by_type.get(LineageNodeType.QUALITY_REPORT.value, set())
        for rep in s.scalars(select(QualityReport).where(QualityReport.id.in_(report_ids))):
            labels[(LineageNodeType.QUALITY_REPORT.value, rep.id)] = (
                f"quality report (score {rep.score:.1f}, {'passed' if rep.passed else 'failed'})"
            )
        nodes = [
            LineageNode(t, i, labels.get((t, i), t))
            for t, ids in sorted(ids_by_type.items())
            for i in sorted(ids)
        ]
        known = {(n.type, n.id) for n in nodes}
        nodes += [
            LineageNode(t, i, label) for (t, i), label in labels.items() if (t, i) not in known
        ]
        return DatasetLineage(nodes, edges)


# ----------------------------------------------------------------------------- sources


def list_data_sources(
    session_factory: sessionmaker[Session], context: SecurityContext
) -> list[tuple[DataSource, int]]:
    """Data sources with their health and the number of datasets the user can see in each."""
    visible = (
        select(func.count(Dataset.id))
        .where(Dataset.source_id == DataSource.id, visible_datasets_clause(context))
        .correlate(DataSource)
        .scalar_subquery()
    )
    with UnitOfWork(session_factory, context.org_id) as uow:
        rows = uow.session.execute(select(DataSource, visible).order_by(DataSource.name)).all()
        return [(src, int(count)) for src, count in rows]


__all__ = [
    "CatalogEntry",
    "DatasetLineage",
    "Grant",
    "annotate_column",
    "dataset_lineage",
    "list_data_sources",
    "list_grants",
    "revoke_grant",
    "search_catalog",
    "set_grant",
    "update_dataset",
]
