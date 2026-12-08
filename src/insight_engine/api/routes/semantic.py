"""Semantic model endpoints (Phase 3c; the model itself was built in 3b).

- ``GET  /api/v1/semantic/model`` - everything the caller may query
- ``POST /api/v1/semantic/entities | joins | dimensions | metrics`` - define (stewards)
- ``PUT  /api/v1/semantic/metrics/{name}`` - publish a new metric version
- ``GET  /api/v1/semantic/metrics/{name}/versions`` - version history
- ``PUT  /api/v1/semantic/settings`` - fiscal year start month (D-27)

There is no DELETE: results and evidence point at entities and metric
versions, and removing them would make earlier answers unexplainable.
Deprecation arrives with the Phase 6 run history.
"""

from __future__ import annotations

import uuid
from datetime import datetime
from typing import Annotated, Literal

from fastapi import APIRouter, Path, status
from pydantic import BaseModel, Field

from insight_engine.api.dependencies import SecurityContextDep, SessionFactoryDep
from insight_engine.persistence.models import MetricVersion
from insight_engine.persistence.unit_of_work import UnitOfWork
from insight_engine.semantic import service
from insight_engine.semantic.intent import Name

router = APIRouter(prefix="/api/v1/semantic", tags=["semantic"])
MetricName = Annotated[str, Path(pattern=r"^[a-z][a-z0-9_]{0,62}$")]
Text = Annotated[str, Field(max_length=2000)]


class EntityIn(BaseModel):
    dataset_id: uuid.UUID
    name: Name
    primary_key: Annotated[str, Field(max_length=63)]
    time_column: Annotated[str | None, Field(max_length=63)] = None
    description: Text | None = None


class EntityOut(BaseModel):
    id: uuid.UUID
    name: str
    dataset_id: uuid.UUID
    primary_key: str
    time_column: str | None


class JoinIn(BaseModel):
    from_entity: Name
    to_entity: Name
    from_column: Annotated[str, Field(max_length=63)]


class JoinOut(JoinIn):
    id: uuid.UUID


class DimensionIn(BaseModel):
    entity: Name
    name: Name
    column: Annotated[str, Field(max_length=63)]
    label: Annotated[str | None, Field(max_length=200)] = None
    description: Text | None = None
    synonyms: Annotated[list[str], Field(max_length=service.MAX_SYNONYMS)] = []


class DimensionOut(BaseModel):
    id: uuid.UUID
    name: str
    entity: str
    column: str


class MetricIn(BaseModel):
    expression: Annotated[str, Field(min_length=1, max_length=2000)]
    kind: Literal["simple", "derived"] = "simple"
    entity: Name | None = None
    filter: Annotated[str | None, Field(max_length=2000)] = None
    label: Annotated[str | None, Field(max_length=200)] = None
    description: Text | None = None
    unit: Annotated[str | None, Field(max_length=50)] = None
    format: Annotated[str | None, Field(max_length=50)] = None
    synonyms: Annotated[list[str], Field(max_length=service.MAX_SYNONYMS)] = []

    def definition(self) -> service.MetricDefinition:
        data = self.model_dump()
        data["synonyms"] = tuple(self.synonyms)
        return service.MetricDefinition(**data)


class NewMetricIn(MetricIn):
    name: Name


class MetricVersionOut(BaseModel):
    id: uuid.UUID
    metric: str
    version_no: int
    kind: str
    expression: str
    filter: str | None
    label: str | None
    description: str | None
    unit: str | None
    format: str | None
    synonyms: list[str]
    definition_hash: str
    created_by: uuid.UUID | None
    created_at: datetime


class SettingsIn(BaseModel):
    fiscal_year_start_month: Annotated[int, Field(ge=1, le=12)]


class ModelEntityOut(BaseModel):
    name: str
    dataset_id: uuid.UUID
    dataset_name: str
    primary_key: str
    time_column: str | None
    version_id: uuid.UUID | None


class ModelJoinOut(BaseModel):
    from_entity: str
    to_entity: str
    from_column: str


class ModelDimensionOut(BaseModel):
    name: str
    entity: str
    column: str
    label: str | None
    pii: bool


class ModelMetricOut(BaseModel):
    name: str
    entity: str
    version_id: uuid.UUID
    version_no: int
    kind: str
    expression: str
    filter: str | None
    label: str | None
    unit: str | None


class ModelOut(BaseModel):
    fiscal_year_start_month: int
    entities: list[ModelEntityOut]
    joins: list[ModelJoinOut]
    dimensions: list[ModelDimensionOut]
    metrics: list[ModelMetricOut]


def _version(name: str, v: MetricVersion) -> MetricVersionOut:
    return MetricVersionOut(
        id=v.id,
        metric=name,
        version_no=v.version_no,
        kind=v.kind,
        expression=v.expression,
        filter=v.filter,
        label=v.label,
        description=v.description,
        unit=v.unit,
        format=v.format,
        synonyms=list(v.synonyms),
        definition_hash=v.definition_hash,
        created_by=v.created_by,
        created_at=v.created_at,
    )


@router.get("/model", response_model=ModelOut)
def get_model(context: SecurityContextDep, session_factory: SessionFactoryDep) -> ModelOut:
    with UnitOfWork(session_factory, context.org_id) as uow:
        model = service.load_model(uow.session, context)
    return ModelOut(
        fiscal_year_start_month=model.fiscal_year_start_month,
        entities=[
            ModelEntityOut.model_validate(e, from_attributes=True)
            for e in sorted(model.entities.values(), key=lambda e: e.name)
        ],
        joins=[ModelJoinOut.model_validate(j, from_attributes=True) for j in model.joins],
        dimensions=[
            ModelDimensionOut.model_validate(d, from_attributes=True)
            for d in sorted(model.dimensions.values(), key=lambda d: d.name)
        ],
        metrics=[
            ModelMetricOut.model_validate(m, from_attributes=True)
            for m in sorted(model.metrics.values(), key=lambda m: m.name)
        ],
    )


@router.post("/entities", response_model=EntityOut, status_code=status.HTTP_201_CREATED)
def create_entity(
    body: EntityIn, context: SecurityContextDep, session_factory: SessionFactoryDep
) -> EntityOut:
    entity = service.create_entity(session_factory, context, **body.model_dump())
    return EntityOut.model_validate(entity, from_attributes=True)


@router.post("/joins", response_model=JoinOut, status_code=status.HTTP_201_CREATED)
def create_join(
    body: JoinIn, context: SecurityContextDep, session_factory: SessionFactoryDep
) -> JoinOut:
    join = service.create_join(session_factory, context, **body.model_dump())
    return JoinOut(id=join.id, **body.model_dump())


@router.post("/dimensions", response_model=DimensionOut, status_code=status.HTTP_201_CREATED)
def create_dimension(
    body: DimensionIn, context: SecurityContextDep, session_factory: SessionFactoryDep
) -> DimensionOut:
    dimension = service.create_dimension(session_factory, context, **body.model_dump())
    return DimensionOut(id=dimension.id, name=body.name, entity=body.entity, column=body.column)


@router.post("/metrics", response_model=MetricVersionOut, status_code=status.HTTP_201_CREATED)
def create_metric(
    body: NewMetricIn, context: SecurityContextDep, session_factory: SessionFactoryDep
) -> MetricVersionOut:
    definition = MetricIn.model_validate(body.model_dump(exclude={"name"})).definition()
    version = service.create_metric(session_factory, context, body.name, definition)
    return _version(body.name, version)


@router.put("/metrics/{name}", response_model=MetricVersionOut)
def update_metric(
    name: MetricName,
    body: MetricIn,
    context: SecurityContextDep,
    session_factory: SessionFactoryDep,
) -> MetricVersionOut:
    version = service.update_metric(session_factory, context, name, body.definition())
    return _version(name, version)


@router.get("/metrics/{name}/versions", response_model=list[MetricVersionOut])
def metric_versions(
    name: MetricName, context: SecurityContextDep, session_factory: SessionFactoryDep
) -> list[MetricVersionOut]:
    return [_version(name, v) for v in service.list_metric_versions(session_factory, context, name)]


@router.put("/settings", response_model=SettingsIn)
def update_settings(
    body: SettingsIn, context: SecurityContextDep, session_factory: SessionFactoryDep
) -> SettingsIn:
    service.set_fiscal_year_start(session_factory, context, body.fiscal_year_start_month)
    return body
