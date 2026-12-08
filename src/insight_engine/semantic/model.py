"""An immutable snapshot of one organisation's semantic model, ready to compile against.

The database tables (``semantic_entities``, ``semantic_joins``...) are loaded
into these plain dataclasses once per query (``semantic.service.load_model``).
The compiler works only on the snapshot, so it is pure and deterministic: the
same snapshot and the same intent always produce the same SQL.

Joins and fan-out
-----------------
Every join goes from a column of one entity to the **primary key** of another,
and a primary key is accepted only if the data proves it unique. So each join
matches *at most one* row on the right: it is **many-to-one**. Following only
such joins from the metric's entity can never multiply rows, which is what
makes ``sum(revenue)`` safe after joining ``orders -> customers -> regions``.

The opposite direction (``customers -> orders``) would multiply each customer
by its number of orders and silently inflate every sum: the classic *fan-out*
(or "chasm trap") bug. It cannot be expressed in this model at all.
"""

from __future__ import annotations

import uuid
from collections import deque
from dataclasses import dataclass, field

from insight_engine.core.errors import QueryRejectedError, ValidationFailedError

MAX_JOIN_DEPTH = 4


@dataclass(frozen=True)
class EntityDef:
    name: str
    dataset_id: uuid.UUID
    dataset_name: str
    primary_key: str
    time_column: str | None
    # The current version's physical table: queries read an exact version, so
    # results are reproducible and the version can be recorded as evidence.
    table: str | None
    version_id: uuid.UUID | None
    column_types: dict[str, str] = field(default_factory=dict)


@dataclass(frozen=True)
class JoinDef:
    from_entity: str
    to_entity: str
    from_column: str


@dataclass(frozen=True)
class DimensionDef:
    name: str
    entity: str
    column: str
    label: str | None = None
    pii: bool = False  # effective classification is PII (catalog.pii)


@dataclass(frozen=True)
class MetricDef:
    name: str
    entity: str
    version_id: uuid.UUID
    version_no: int
    kind: str  # simple | derived
    expression: str
    filter: str | None = None
    label: str | None = None
    unit: str | None = None


@dataclass(frozen=True)
class SemanticModel:
    schema: str
    entities: dict[str, EntityDef]
    joins: tuple[JoinDef, ...]
    dimensions: dict[str, DimensionDef]
    metrics: dict[str, MetricDef]
    fiscal_year_start_month: int = 1


def join_paths(base: str, joins: tuple[JoinDef, ...] | list[JoinDef]) -> dict[str, list[JoinDef]]:
    """Every entity reachable from ``base`` with the single join path to it.

    Raises ValidationFailedError when an entity is reachable by two different
    paths: "orders -> customers -> regions" and "orders -> stores -> regions"
    would give two different answers to "revenue by region", so the model must
    say which one it means (declare one join, or two separate entities).
    """
    outgoing: dict[str, list[JoinDef]] = {}
    for join in joins:
        outgoing.setdefault(join.from_entity, []).append(join)
    paths: dict[str, list[JoinDef]] = {base: []}
    queue: deque[str] = deque([base])
    while queue:
        current = queue.popleft()
        for join in sorted(outgoing.get(current, []), key=lambda j: j.to_entity):
            path = [*paths[current], join]
            if join.to_entity in paths:
                if join.to_entity == base or paths[join.to_entity] != path:
                    raise ValidationFailedError(
                        f"{join.to_entity!r} can be reached from {base!r} in more than one way; "
                        "keep one join path so results are unambiguous."
                    )
                continue
            if len(path) > MAX_JOIN_DEPTH:
                continue  # deeper entities are simply not reachable
            paths[join.to_entity] = path
            queue.append(join.to_entity)
    return paths


def path_to(model: SemanticModel, base: str, target: str) -> list[JoinDef]:
    paths = join_paths(base, model.joins)
    if target not in paths:
        raise QueryRejectedError(
            f"{target!r} is not reachable from {base!r}: declare a join from {base!r} first."
        )
    return paths[target]
