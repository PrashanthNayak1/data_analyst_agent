"""Catalog and governance endpoints (Phase 3a).

- ``GET  /api/v1/catalog/search`` - find datasets (FR-CAT-01)
- ``PATCH /api/v1/datasets/{id}`` - description, tags, owner, classification
- ``PATCH /api/v1/datasets/{id}/columns/{name}`` - column description, semantic type, class
- ``GET/PUT/DELETE /api/v1/datasets/{id}/permissions[/{user_id}]`` - dataset ACL (FR-CAT-06)
- ``GET  /api/v1/datasets/{id}/lineage`` - lineage graph (FR-CAT-05)
- ``GET  /api/v1/data-sources`` - source health (FR-CAT-07)

PATCH bodies use "only what you send changes": a field left out keeps its
value, a field sent as ``null`` is cleared.
"""

from __future__ import annotations

import uuid
from datetime import datetime
from typing import Annotated

from fastapi import APIRouter, Path, Query
from pydantic import BaseModel, Field

from insight_engine.api.dependencies import SecurityContextDep, SessionFactoryDep
from insight_engine.catalog import service
from insight_engine.domain.enums import ColumnClassification, DatasetPermissionLevel

router = APIRouter(prefix="/api/v1", tags=["catalog"])


class CatalogEntryOut(BaseModel):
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
    last_loaded_at: datetime | None
    quality_score: float | None
    quality_passed: bool | None
    matched_on: list[str]


class DatasetPatch(BaseModel):
    description: str | None = Field(default=None, max_length=service.MAX_DESCRIPTION)
    tags: list[str] | None = Field(default=None, max_length=service.MAX_TAGS)
    owner_user_id: uuid.UUID | None = None
    classification: ColumnClassification | None = None


class DatasetMetadataOut(BaseModel):
    id: uuid.UUID
    name: str
    description: str | None
    tags: list[str]
    owner_user_id: uuid.UUID | None
    classification: str
    certified: bool


class ColumnPatch(BaseModel):
    description: str | None = Field(default=None, max_length=service.MAX_DESCRIPTION)
    semantic_type: str | None = Field(default=None, max_length=50)
    classification: ColumnClassification | None = None


class ColumnAnnotationOut(BaseModel):
    column_name: str
    description: str | None
    semantic_type: str | None
    classification: str | None
    updated_by: uuid.UUID | None
    updated_at: datetime


class GrantIn(BaseModel):
    level: DatasetPermissionLevel


class GrantOut(BaseModel):
    user_id: uuid.UUID
    email: str
    display_name: str | None
    level: str
    granted_by: uuid.UUID | None
    updated_at: datetime


class PermissionsOut(BaseModel):
    restricted: bool  # false: no grants, every organisation member can see the dataset
    grants: list[GrantOut]


class LineageNodeOut(BaseModel):
    type: str
    id: uuid.UUID
    label: str


class LineageEdgeOut(BaseModel):
    from_type: str
    from_id: uuid.UUID
    to_type: str
    to_id: uuid.UUID
    relation: str


class LineageOut(BaseModel):
    nodes: list[LineageNodeOut]
    edges: list[LineageEdgeOut]


class DataSourceOut(BaseModel):
    id: uuid.UUID
    name: str
    kind: str
    health_status: str
    last_success_at: datetime | None
    last_failure_at: datetime | None
    failure_count: int
    last_error: str | None
    dataset_count: int


def _permissions(grants: list[service.Grant]) -> PermissionsOut:
    return PermissionsOut(
        restricted=bool(grants),
        grants=[GrantOut.model_validate(g, from_attributes=True) for g in grants],
    )


@router.get("/catalog/search", response_model=list[CatalogEntryOut])
def search(
    context: SecurityContextDep,
    session_factory: SessionFactoryDep,
    q: Annotated[str | None, Query(max_length=service.MAX_QUERY)] = None,
    tag: Annotated[str | None, Query(max_length=service.MAX_TAG)] = None,
    certified: bool | None = None,
    limit: Annotated[int, Query(ge=1, le=service.MAX_LIMIT)] = 50,
    offset: Annotated[int, Query(ge=0)] = 0,
) -> list[CatalogEntryOut]:
    entries = service.search_catalog(
        session_factory,
        context,
        query=q,
        tag=tag,
        certified=certified,
        limit=limit,
        offset=offset,
    )
    return [CatalogEntryOut.model_validate(e, from_attributes=True) for e in entries]


@router.patch("/datasets/{dataset_id}", response_model=DatasetMetadataOut)
def update_dataset(
    dataset_id: uuid.UUID,
    body: DatasetPatch,
    context: SecurityContextDep,
    session_factory: SessionFactoryDep,
) -> DatasetMetadataOut:
    dataset = service.update_dataset(
        session_factory, context, dataset_id, body.model_dump(exclude_unset=True)
    )
    return DatasetMetadataOut.model_validate(dataset, from_attributes=True)


@router.patch("/datasets/{dataset_id}/columns/{column_name}", response_model=ColumnAnnotationOut)
def annotate_column(
    dataset_id: uuid.UUID,
    column_name: Annotated[str, Path(max_length=63)],
    body: ColumnPatch,
    context: SecurityContextDep,
    session_factory: SessionFactoryDep,
) -> ColumnAnnotationOut:
    note = service.annotate_column(
        session_factory, context, dataset_id, column_name, body.model_dump(exclude_unset=True)
    )
    return ColumnAnnotationOut.model_validate(note, from_attributes=True)


@router.get("/datasets/{dataset_id}/permissions", response_model=PermissionsOut)
def list_permissions(
    dataset_id: uuid.UUID, context: SecurityContextDep, session_factory: SessionFactoryDep
) -> PermissionsOut:
    return _permissions(service.list_grants(session_factory, context, dataset_id))


@router.put("/datasets/{dataset_id}/permissions/{user_id}", response_model=PermissionsOut)
def set_permission(
    dataset_id: uuid.UUID,
    user_id: uuid.UUID,
    body: GrantIn,
    context: SecurityContextDep,
    session_factory: SessionFactoryDep,
) -> PermissionsOut:
    return _permissions(
        service.set_grant(session_factory, context, dataset_id, user_id, body.level)
    )


@router.delete("/datasets/{dataset_id}/permissions/{user_id}", response_model=PermissionsOut)
def revoke_permission(
    dataset_id: uuid.UUID,
    user_id: uuid.UUID,
    context: SecurityContextDep,
    session_factory: SessionFactoryDep,
) -> PermissionsOut:
    return _permissions(service.revoke_grant(session_factory, context, dataset_id, user_id))


@router.get("/datasets/{dataset_id}/lineage", response_model=LineageOut)
def lineage(
    dataset_id: uuid.UUID, context: SecurityContextDep, session_factory: SessionFactoryDep
) -> LineageOut:
    graph = service.dataset_lineage(session_factory, context, dataset_id)
    return LineageOut(
        nodes=[LineageNodeOut.model_validate(n, from_attributes=True) for n in graph.nodes],
        edges=[LineageEdgeOut.model_validate(e, from_attributes=True) for e in graph.edges],
    )


@router.get("/data-sources", response_model=list[DataSourceOut])
def data_sources(
    context: SecurityContextDep, session_factory: SessionFactoryDep
) -> list[DataSourceOut]:
    return [
        DataSourceOut(
            id=src.id,
            name=src.name,
            kind=src.kind,
            health_status=src.health_status,
            last_success_at=src.last_success_at,
            last_failure_at=src.last_failure_at,
            failure_count=src.failure_count,
            last_error=src.last_error,
            dataset_count=count,
        )
        for src, count in service.list_data_sources(session_factory, context)
    ]
