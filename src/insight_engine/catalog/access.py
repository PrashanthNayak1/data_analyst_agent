"""Per-dataset access control (FR-CAT-06).

Two layers decide what a user may do (docs/architecture/07-security-architecture.md):

1. **RBAC** - the organisation role says which *actions* exist for the user
   (only admins and data stewards change data or quality rules).
2. **ACL** - grants on a dataset say which *data* the user may see or change.

The ACL rules, in one place so every use case applies them the same way:

- Organisation admins see and manage every dataset.
- A dataset with **no grants** keeps the Phase 2 behaviour: every member sees
  it, and admins and stewards may change it. Turning access control on is
  opt-in per dataset, so nothing that worked before breaks.
- A dataset **with grants** is visible only to users holding a grant.
  ``reader`` may read; ``editor`` may also change it (if the role allows);
  ``owner`` may also manage the grants.
- A hidden dataset answers **404, not 403**: a user must not learn that a
  dataset they cannot see exists. Row-level security already gives the same
  answer for other organisations' datasets.

The SQL filter (:func:`visible_datasets_clause`) and the per-object check
(:func:`access_for`) implement the same rules; tests check both.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass

from sqlalchemy import ColumnElement, exists, or_, select, true
from sqlalchemy.orm import Session

from insight_engine.core.errors import NotFoundError, PermissionDeniedError
from insight_engine.domain.enums import DatasetPermissionLevel, OrgRole
from insight_engine.iam.context import SecurityContext
from insight_engine.persistence.models import Dataset, DatasetPermission, DatasetVersion

STEWARD_ROLES = frozenset({OrgRole.ORG_ADMIN, OrgRole.DATA_STEWARD})
"""Roles that may change data, metadata and quality rules (RBAC layer)."""

_RANK = {
    DatasetPermissionLevel.READER: 1,
    DatasetPermissionLevel.EDITOR: 2,
    DatasetPermissionLevel.OWNER: 3,
}


@dataclass(frozen=True, slots=True)
class DatasetAccess:
    """What the current user may do with one dataset."""

    restricted: bool  # the dataset has at least one grant
    level: DatasetPermissionLevel | None  # the user's own grant, if any
    can_read: bool
    can_edit: bool
    can_manage_grants: bool
    can_see_pii: bool


def _decide(
    context: SecurityContext, *, restricted: bool, level: DatasetPermissionLevel | None
) -> DatasetAccess:
    admin = context.role is OrgRole.ORG_ADMIN
    steward = context.role in STEWARD_ROLES
    rank = _RANK[level] if level is not None else 0
    can_read = admin or not restricted or rank >= 1
    can_edit = admin or (
        steward and (not restricted or rank >= _RANK[DatasetPermissionLevel.EDITOR])
    )
    can_manage = admin or (
        steward and (not restricted or rank == _RANK[DatasetPermissionLevel.OWNER])
    )
    return DatasetAccess(
        restricted=restricted,
        level=level,
        can_read=can_read,
        can_edit=can_edit,
        can_manage_grants=can_manage,
        # Raw PII is for the roles that approve sensitive-data access (security matrix),
        # and only on datasets they may read at all.
        can_see_pii=can_read and steward,
    )


def access_for(s: Session, context: SecurityContext, dataset_id: uuid.UUID) -> DatasetAccess:
    grants = s.execute(
        select(DatasetPermission.user_id, DatasetPermission.level).where(
            DatasetPermission.dataset_id == dataset_id
        )
    ).all()
    own = next(
        (DatasetPermissionLevel(g.level) for g in grants if g.user_id == context.user_id), None
    )
    return _decide(context, restricted=bool(grants), level=own)


def visible_datasets_clause(context: SecurityContext) -> ColumnElement[bool]:
    """WHERE clause for queries over ``Dataset``: only datasets the user may read."""
    if context.role is OrgRole.ORG_ADMIN:
        return true()
    any_grant = exists().where(DatasetPermission.dataset_id == Dataset.id)
    own_grant = exists().where(
        DatasetPermission.dataset_id == Dataset.id,
        DatasetPermission.user_id == context.user_id,
    )
    return or_(~any_grant, own_grant)


def readable_dataset(s: Session, context: SecurityContext, dataset_id: uuid.UUID) -> Dataset:
    """Load a dataset the user may read, or raise NotFound (never reveal hidden ones)."""
    dataset, _ = readable_dataset_with_access(s, context, dataset_id)
    return dataset


def readable_dataset_with_access(
    s: Session, context: SecurityContext, dataset_id: uuid.UUID
) -> tuple[Dataset, DatasetAccess]:
    dataset = s.get(Dataset, dataset_id)
    if dataset is None:  # RLS: other organisations' datasets are "not found" too
        raise NotFoundError("Dataset not found.")
    access = access_for(s, context, dataset_id)
    if not access.can_read:
        raise NotFoundError("Dataset not found.")
    return dataset, access


def editable_dataset(
    s: Session, context: SecurityContext, dataset_id: uuid.UUID, action: str
) -> Dataset:
    """Load a dataset the user may change. Hidden: 404; visible but read-only: 403."""
    dataset, access = readable_dataset_with_access(s, context, dataset_id)
    if not access.can_edit:
        raise PermissionDeniedError(f"You do not have permission to {action} for this dataset.")
    return dataset


def require_steward(context: SecurityContext, action: str) -> None:
    """RBAC check for actions that only admins and stewards may perform."""
    if context.role not in STEWARD_ROLES:
        raise PermissionDeniedError(f"Only organisation admins and data stewards can {action}.")


def ensure_job_visible(s: Session, context: SecurityContext, payload: dict[str, object]) -> None:
    """Jobs name their dataset; a job about a hidden dataset is "not found" as well."""
    dataset_id = payload.get("dataset_id")
    version_id = payload.get("version_id")
    if dataset_id is None and version_id is not None:
        version = s.get(DatasetVersion, uuid.UUID(str(version_id)))
        dataset_id = version.dataset_id if version is not None else None
    if dataset_id is not None and not access_for(s, context, uuid.UUID(str(dataset_id))).can_read:
        raise NotFoundError("Job not found.")
