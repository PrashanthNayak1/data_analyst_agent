"""Semantic model use cases: define entities, joins, dimensions and versioned metrics,
and load the snapshot the compiler works on.

Who may change the model (security matrix): organisation admins and data
stewards, on datasets they may edit (``catalog.access``). Analysts "propose"
in a later phase. Every definition is validated against the data *when it is
made*, so problems surface to the steward, not to the person asking a
question later:

- a primary key must be unique and non-null in the current version's profile;
- a join's column must be comparable with the target's primary key, and the
  join graph must stay unambiguous (one path between any two entities);
- metric expressions must pass the allowlist and use existing columns;
- derived metrics may only combine metrics of one entity, without cycles.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from typing import Any

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session, sessionmaker

from insight_engine.catalog.access import (
    editable_dataset,
    readable_dataset,
    require_steward,
    visible_datasets_clause,
)
from insight_engine.catalog.columns import effective_pii_columns
from insight_engine.core.errors import ConflictError, NotFoundError, ValidationFailedError
from insight_engine.core.ids import uuid7
from insight_engine.iam.context import SecurityContext
from insight_engine.persistence.models import (
    AuditEvent,
    ColumnProfile,
    Dataset,
    DatasetColumn,
    DatasetVersion,
    Metric,
    MetricVersion,
    Organization,
    SemanticDimension,
    SemanticEntity,
    SemanticJoin,
)
from insight_engine.persistence.unit_of_work import UnitOfWork
from insight_engine.quality.rules import type_family
from insight_engine.semantic import expressions
from insight_engine.semantic.compiler import TEMPORAL
from insight_engine.semantic.model import (
    DimensionDef,
    EntityDef,
    JoinDef,
    MetricDef,
    SemanticModel,
    join_paths,
)

FISCAL_SETTING = "fiscal_year_start_month"
MAX_SYNONYMS = 20


def _audit(
    s: Session, context: SecurityContext, action: str, target: str, details: dict[str, Any]
) -> None:
    s.add(
        AuditEvent(
            id=uuid7(),
            org_id=context.org_id,
            actor_user_id=context.user_id,
            action=action,
            target_type="semantic_model",
            target_id=target,
            details=details,
        )
    )


def _columns(s: Session, dataset: Dataset) -> dict[str, str]:
    if dataset.current_version_id is None:
        raise ConflictError(f"Dataset {dataset.name!r} has no loaded version yet.")
    return {
        c.name: c.physical_type
        for c in s.scalars(
            select(DatasetColumn).where(DatasetColumn.version_id == dataset.current_version_id)
        )
    }


def _entity_by_name(s: Session, context: SecurityContext, name: str) -> SemanticEntity:
    entity = s.scalars(select(SemanticEntity).where(SemanticEntity.name == name)).one_or_none()
    if entity is None:
        raise NotFoundError(f"Entity {name!r} not found.")
    readable_dataset(s, context, entity.dataset_id)  # hidden dataset: hidden entity
    return entity


def _clean_synonyms(synonyms: list[str] | None) -> list[str]:
    cleaned = sorted({x.strip().lower() for x in synonyms or [] if x.strip()})
    if len(cleaned) > MAX_SYNONYMS or any(len(x) > 100 for x in cleaned):
        raise ValidationFailedError(f"At most {MAX_SYNONYMS} synonyms of up to 100 characters.")
    return cleaned


def _flush(s: Session, what: str) -> None:
    try:
        s.flush()
    except IntegrityError:
        raise ConflictError(f"{what} already exists.") from None


def _name_free(s: Session, name: str, *, for_metric: bool) -> None:
    """Metrics and dimensions share one namespace: an intent names them both."""
    other = SemanticDimension if for_metric else Metric
    if s.scalar(select(other.id).where(other.name == name)) is not None:
        kind = "dimension" if for_metric else "metric"
        raise ConflictError(f"A {kind} named {name!r} already exists.")


# ----------------------------------------------------------------------------- entities


def create_entity(
    session_factory: sessionmaker[Session],
    context: SecurityContext,
    *,
    dataset_id: uuid.UUID,
    name: str,
    primary_key: str,
    time_column: str | None = None,
    description: str | None = None,
) -> SemanticEntity:
    require_steward(context, "define the semantic model")
    with UnitOfWork(session_factory, context.org_id) as uow:
        s = uow.session
        dataset = editable_dataset(s, context, dataset_id, "define entities")
        columns = _columns(s, dataset)
        if primary_key not in columns:
            raise ValidationFailedError(f"Unknown column {primary_key!r}.")
        if time_column is not None and columns.get(time_column) not in TEMPORAL:
            raise ValidationFailedError(f"{time_column!r} is not a date or timestamp column.")
        _require_unique(s, dataset, primary_key)
        entity = SemanticEntity(
            id=uuid7(),
            org_id=context.org_id,
            dataset_id=dataset_id,
            name=name,
            primary_key=primary_key,
            time_column=time_column,
            description=description,
            created_by=context.user_id,
        )
        s.add(entity)
        _flush(s, f"An entity named {name!r} (or one for this dataset)")
        _audit(s, context, "semantic.entity_created", str(entity.id), {"name": name})
        s.refresh(entity)
        return entity


def _require_unique(s: Session, dataset: Dataset, column: str) -> None:
    """A primary key must be proven unique and complete by the current profile."""
    profile = s.scalars(
        select(ColumnProfile)
        .join(DatasetColumn, DatasetColumn.id == ColumnProfile.column_id)
        .where(
            DatasetColumn.version_id == dataset.current_version_id,
            DatasetColumn.name == column,
        )
    ).one_or_none()
    if profile is None:
        raise ConflictError("The dataset has no profile yet; wait for its quality assessment.")
    if profile.null_count or profile.distinct_count != profile.row_count:
        raise ValidationFailedError(
            f"{column!r} cannot be the primary key: it has {profile.null_count} missing and "
            f"{profile.row_count - profile.null_count - profile.distinct_count} repeated values. "
            "Joins to a non-unique key would multiply rows (fan-out)."
        )


# ----------------------------------------------------------------------------- joins


def create_join(
    session_factory: sessionmaker[Session],
    context: SecurityContext,
    *,
    from_entity: str,
    to_entity: str,
    from_column: str,
) -> SemanticJoin:
    """Declare that ``from_entity.from_column`` references ``to_entity``'s primary key."""
    require_steward(context, "define the semantic model")
    with UnitOfWork(session_factory, context.org_id) as uow:
        s = uow.session
        source = _entity_by_name(s, context, from_entity)
        target = _entity_by_name(s, context, to_entity)
        if source.id == target.id:
            raise ValidationFailedError("An entity cannot join to itself.")
        from_dataset = editable_dataset(s, context, source.dataset_id, "define joins")
        to_dataset = readable_dataset(s, context, target.dataset_id)
        from_types, to_types = _columns(s, from_dataset), _columns(s, to_dataset)
        if from_column not in from_types:
            raise ValidationFailedError(f"Unknown column {from_column!r} in {from_entity!r}.")
        if type_family(from_types[from_column]) != type_family(to_types[target.primary_key]):
            raise ValidationFailedError(
                f"{from_entity}.{from_column} ({from_types[from_column]}) cannot be compared with "
                f"{to_entity}.{target.primary_key} ({to_types[target.primary_key]})."
            )
        # The key may have stopped being unique since the entity was declared.
        _require_unique(s, to_dataset, target.primary_key)
        joins = [*_join_names(s), JoinDef(from_entity, to_entity, from_column)]
        for entity_name in s.scalars(select(SemanticEntity.name)):
            join_paths(entity_name, joins)  # raises on ambiguous paths
        join = SemanticJoin(
            id=uuid7(),
            org_id=context.org_id,
            from_entity_id=source.id,
            to_entity_id=target.id,
            from_column=from_column,
            created_by=context.user_id,
        )
        s.add(join)
        _flush(s, f"A join from {from_entity!r} to {to_entity!r}")
        _audit(
            s,
            context,
            "semantic.join_created",
            str(join.id),
            {"from": from_entity, "to": to_entity, "column": from_column},
        )
        return join


def _join_names(s: Session) -> list[JoinDef]:
    entities = {e.id: e.name for e in s.scalars(select(SemanticEntity))}
    return [
        JoinDef(entities[j.from_entity_id], entities[j.to_entity_id], j.from_column)
        for j in s.scalars(select(SemanticJoin))
    ]


# ----------------------------------------------------------------------------- dimensions


def create_dimension(
    session_factory: sessionmaker[Session],
    context: SecurityContext,
    *,
    entity: str,
    name: str,
    column: str,
    label: str | None = None,
    description: str | None = None,
    synonyms: list[str] | None = None,
) -> SemanticDimension:
    require_steward(context, "define the semantic model")
    with UnitOfWork(session_factory, context.org_id) as uow:
        s = uow.session
        owner = _entity_by_name(s, context, entity)
        dataset = editable_dataset(s, context, owner.dataset_id, "define dimensions")
        if column not in _columns(s, dataset):
            raise ValidationFailedError(f"Unknown column {column!r} in {entity!r}.")
        _name_free(s, name, for_metric=False)
        dimension = SemanticDimension(
            id=uuid7(),
            org_id=context.org_id,
            entity_id=owner.id,
            name=name,
            column_name=column,
            label=label,
            description=description,
            synonyms=_clean_synonyms(synonyms),
        )
        s.add(dimension)
        _flush(s, f"A dimension named {name!r}")
        _audit(s, context, "semantic.dimension_created", str(dimension.id), {"name": name})
        s.refresh(dimension)
        return dimension


# ----------------------------------------------------------------------------- metrics


@dataclass(frozen=True)
class MetricDefinition:
    expression: str
    kind: str = "simple"  # simple | derived
    entity: str | None = None  # required for simple metrics
    filter: str | None = None
    label: str | None = None
    description: str | None = None
    unit: str | None = None
    format: str | None = None
    synonyms: tuple[str, ...] = ()


def _validated(
    s: Session, context: SecurityContext, name: str, definition: MetricDefinition
) -> tuple[SemanticEntity, str, str | None]:
    """Check a definition; return its entity and canonical expression and filter."""
    if definition.kind == "simple":
        if definition.entity is None:
            raise ValidationFailedError("A simple metric needs an entity.")
        entity = _entity_by_name(s, context, definition.entity)
        columns = _columns(s, readable_dataset(s, context, entity.dataset_id))
        parsed = expressions.parse_simple(definition.expression)
        row_filter = expressions.parse_filter(definition.filter) if definition.filter else None
        used = parsed.columns | (row_filter.columns if row_filter else frozenset())
        unknown = sorted(used - set(columns))
        if unknown:
            raise ValidationFailedError(
                f"Unknown column(s) in {entity.name!r}: {', '.join(unknown)}."
            )
        return entity, parsed.canonical, row_filter.canonical if row_filter else None
    if definition.kind != "derived":
        raise ValidationFailedError("kind must be 'simple' or 'derived'.")
    if definition.filter:
        raise ValidationFailedError("Derived metrics take their filters from their parts.")
    parsed = expressions.parse_derived(definition.expression)
    parts = {m.name: m for m in s.scalars(select(Metric).where(Metric.name.in_(parsed.columns)))}
    missing = sorted(parsed.columns - set(parts))
    if missing:
        raise ValidationFailedError(f"Unknown metric(s): {', '.join(missing)}.")
    if name in parsed.columns:
        raise ValidationFailedError("A metric cannot reference itself.")
    entity_ids = {m.entity_id for m in parts.values()}
    if len(entity_ids) != 1:
        raise ValidationFailedError("A derived metric can only combine metrics of one entity.")
    entity = s.get_one(SemanticEntity, entity_ids.pop())
    readable_dataset(s, context, entity.dataset_id)
    _check_no_cycle(s, name, set(parsed.columns))
    return entity, parsed.canonical, None


def _check_no_cycle(s: Session, name: str, direct: set[str]) -> None:
    """Following derived metrics' references from ``direct`` must never reach ``name``."""
    current = {
        m.name: v
        for m, v in s.execute(
            select(Metric, MetricVersion).join(
                MetricVersion,
                (MetricVersion.metric_id == Metric.id)
                & (MetricVersion.version_no == Metric.current_version_no),
            )
        )
    }
    pending, seen = list(direct), set()
    while pending:
        item = pending.pop()
        if item == name:
            raise ValidationFailedError(f"Metric {name!r} would depend on itself.")
        if item in seen or item not in current:
            continue
        seen.add(item)
        if current[item].kind == "derived":
            pending.extend(expressions.parse_derived(current[item].expression).columns)


def _new_version(
    context: SecurityContext,
    metric: Metric,
    version_no: int,
    definition: MetricDefinition,
    canonical: str,
    canonical_filter: str | None,
) -> MetricVersion:
    return MetricVersion(
        id=uuid7(),
        org_id=context.org_id,
        metric_id=metric.id,
        version_no=version_no,
        kind=definition.kind,
        expression=canonical,
        filter=canonical_filter,
        label=definition.label,
        description=definition.description,
        unit=definition.unit,
        format=definition.format,
        synonyms=_clean_synonyms(list(definition.synonyms)),
        definition_hash=expressions.definition_hash(definition.kind, canonical, canonical_filter),
        created_by=context.user_id,
    )


def create_metric(
    session_factory: sessionmaker[Session],
    context: SecurityContext,
    name: str,
    definition: MetricDefinition,
) -> MetricVersion:
    require_steward(context, "define metrics")
    with UnitOfWork(session_factory, context.org_id) as uow:
        s = uow.session
        _name_free(s, name, for_metric=True)
        entity, canonical, canonical_filter = _validated(s, context, name, definition)
        editable_dataset(s, context, entity.dataset_id, "define metrics")
        metric = Metric(
            id=uuid7(),
            org_id=context.org_id,
            name=name,
            entity_id=entity.id,
            owner_user_id=context.user_id,
            current_version_no=1,
        )
        s.add(metric)
        _flush(s, f"A metric named {name!r}")
        version = _new_version(context, metric, 1, definition, canonical, canonical_filter)
        s.add(version)
        s.flush()
        _audit(s, context, "semantic.metric_created", str(metric.id), {"name": name, "version": 1})
        s.refresh(version)
        return version


def update_metric(
    session_factory: sessionmaker[Session],
    context: SecurityContext,
    name: str,
    definition: MetricDefinition,
) -> MetricVersion:
    """Publish a new version. Old versions stay, so earlier results remain explainable."""
    require_steward(context, "define metrics")
    with UnitOfWork(session_factory, context.org_id) as uow:
        s = uow.session
        metric = s.scalars(select(Metric).where(Metric.name == name)).one_or_none()
        if metric is None:
            raise NotFoundError(f"Metric {name!r} not found.")
        entity, canonical, canonical_filter = _validated(s, context, name, definition)
        if entity.id != metric.entity_id:
            raise ValidationFailedError("A metric cannot move to another entity; create a new one.")
        editable_dataset(s, context, entity.dataset_id, "define metrics")
        current = s.scalars(
            select(MetricVersion).where(
                MetricVersion.metric_id == metric.id,
                MetricVersion.version_no == metric.current_version_no,
            )
        ).one()
        digest = expressions.definition_hash(definition.kind, canonical, canonical_filter)
        if digest == current.definition_hash:
            return current  # same meaning: no new version
        version = _new_version(
            context, metric, metric.current_version_no + 1, definition, canonical, canonical_filter
        )
        s.add(version)
        metric.current_version_no = version.version_no
        s.flush()
        _audit(
            s,
            context,
            "semantic.metric_versioned",
            str(metric.id),
            {"name": name, "version": version.version_no},
        )
        s.refresh(version)
        return version


def list_metric_versions(
    session_factory: sessionmaker[Session], context: SecurityContext, name: str
) -> list[MetricVersion]:
    """Every version of a metric, oldest first; hidden like its entity's dataset."""
    with UnitOfWork(session_factory, context.org_id) as uow:
        s = uow.session
        metric = s.scalars(select(Metric).where(Metric.name == name)).one_or_none()
        if metric is None:
            raise NotFoundError(f"Metric {name!r} not found.")
        entity = s.get_one(SemanticEntity, metric.entity_id)
        try:
            readable_dataset(s, context, entity.dataset_id)
        except NotFoundError:
            raise NotFoundError(f"Metric {name!r} not found.") from None
        return list(
            s.scalars(
                select(MetricVersion)
                .where(MetricVersion.metric_id == metric.id)
                .order_by(MetricVersion.version_no)
            )
        )


# ----------------------------------------------------------------------------- settings


def set_fiscal_year_start(
    session_factory: sessionmaker[Session], context: SecurityContext, month: int
) -> None:
    """Organisation setting (D-27): the first month of the fiscal year (1 = calendar year)."""
    require_steward(context, "change fiscal settings")
    if not 1 <= month <= 12:
        raise ValidationFailedError("The fiscal year must start in month 1-12.")
    with UnitOfWork(session_factory, context.org_id) as uow:
        org = uow.session.get_one(Organization, context.org_id)
        org.settings = {**org.settings, FISCAL_SETTING: month}
        _audit(
            uow.session, context, "org.fiscal_year_changed", str(context.org_id), {"month": month}
        )


def fiscal_year_start_month(s: Session, context: SecurityContext) -> int:
    month: int = s.get_one(Organization, context.org_id).settings.get(FISCAL_SETTING, 1)
    return month


# ----------------------------------------------------------------------------- snapshot


def load_model(s: Session, context: SecurityContext) -> SemanticModel:
    """Everything the user may query, as one immutable snapshot.

    Entities on datasets the user cannot read are left out entirely, and so
    are their joins, dimensions and metrics: for this user they do not exist.
    """
    org = s.get_one(Organization, context.org_id)
    rows = s.execute(
        select(SemanticEntity, Dataset, DatasetVersion)
        .join(Dataset, Dataset.id == SemanticEntity.dataset_id)
        .outerjoin(DatasetVersion, DatasetVersion.id == Dataset.current_version_id)
        .where(visible_datasets_clause(context))
    ).all()
    entities: dict[str, EntityDef] = {}
    names_by_id: dict[uuid.UUID, str] = {}
    pii_by_entity: dict[str, set[str]] = {}
    for entity, dataset, version in rows:
        types: dict[str, str] = {}
        if version is not None:
            types = {
                c.name: c.physical_type
                for c in s.scalars(
                    select(DatasetColumn).where(DatasetColumn.version_id == version.id)
                )
            }
            pii_by_entity[entity.name] = effective_pii_columns(s, dataset.id, version.id)
        entities[entity.name] = EntityDef(
            name=entity.name,
            dataset_id=dataset.id,
            dataset_name=dataset.name,
            primary_key=entity.primary_key,
            time_column=entity.time_column,
            table=version.warehouse_table if version is not None else None,
            version_id=version.id if version is not None else None,
            column_types=types,
        )
        names_by_id[entity.id] = entity.name
    joins = tuple(
        JoinDef(names_by_id[j.from_entity_id], names_by_id[j.to_entity_id], j.from_column)
        for j in s.scalars(select(SemanticJoin).order_by(SemanticJoin.id))
        if j.from_entity_id in names_by_id and j.to_entity_id in names_by_id
    )
    dimensions = {
        d.name: DimensionDef(
            name=d.name,
            entity=names_by_id[d.entity_id],
            column=d.column_name,
            label=d.label,
            pii=d.column_name in pii_by_entity.get(names_by_id[d.entity_id], set()),
        )
        for d in s.scalars(select(SemanticDimension))
        if d.entity_id in names_by_id
    }
    metrics = {
        m.name: MetricDef(
            name=m.name,
            entity=names_by_id[m.entity_id],
            version_id=v.id,
            version_no=v.version_no,
            kind=v.kind,
            expression=v.expression,
            filter=v.filter,
            label=v.label,
            unit=v.unit,
        )
        for m, v in s.execute(
            select(Metric, MetricVersion).join(
                MetricVersion,
                (MetricVersion.metric_id == Metric.id)
                & (MetricVersion.version_no == Metric.current_version_no),
            )
        )
        if m.entity_id in names_by_id
    }
    month = fiscal_year_start_month(s, context)
    return SemanticModel(
        schema=org.warehouse_schema,
        entities=entities,
        joins=joins,
        dimensions=dimensions,
        metrics=metrics,
        fiscal_year_start_month=int(month) if isinstance(month, int) and 1 <= month <= 12 else 1,
    )
