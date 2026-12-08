"""Effective column metadata: detected facts merged with steward decisions.

Three sources describe a column:

- ``dataset_columns`` - what ingestion detected for one version (type, semantic type);
- ``column_profiles`` - statistics and PII *suggestions* from the assessment job;
- ``column_annotations`` - what a steward decided (description, semantic type
  override, classification). Keyed by column name, so decisions carry over to
  new versions with the same column.

This module merges them and applies masking, so every endpoint that shows
column values (profiles, quality issues) hides PII the same way.
"""

from __future__ import annotations

import uuid
from collections.abc import Iterable
from dataclasses import dataclass, field
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from insight_engine.catalog import pii
from insight_engine.catalog.access import DatasetAccess
from insight_engine.domain.enums import ColumnClassification
from insight_engine.persistence.models import ColumnAnnotation, ColumnProfile, DatasetColumn

PROFILE_FIELDS = (
    "row_count",
    "null_count",
    "distinct_count",
    "min_value",
    "max_value",
    "mean",
    "median",
    "stddev",
    "top_values",
    "histogram",
    "outliers",
    "details",
)


@dataclass(frozen=True)
class ColumnView:
    name: str
    source_name: str
    ordinal: int
    physical_type: str
    detected_semantic_type: str | None
    semantic_type: str | None  # the steward's override, else the detected type
    description: str | None
    classification: ColumnClassification  # enforced value (see pii.effective_classification)
    classification_reviewed: bool
    pii_suggestion: dict[str, Any] | None
    masked: bool  # values in ``profile`` were hidden from this user
    profile: dict[str, Any] | None = field(default=None)


def _mask_profile(profile: dict[str, Any]) -> dict[str, Any]:
    masked = dict(profile)
    masked["min_value"] = pii.mask_value(profile["min_value"])
    masked["max_value"] = pii.mask_value(profile["max_value"])
    masked["top_values"] = [{**tv, "value": pii.MASK} for tv in profile["top_values"]]
    # Bucket bounds would reveal the minimum and maximum.
    masked["histogram"] = None
    if profile["outliers"]:
        masked["outliers"] = {
            **profile["outliers"],
            "samples": [{**s, "value": pii.MASK} for s in profile["outliers"].get("samples", [])],
        }
    return masked


def annotations_for(s: Session, dataset_id: uuid.UUID) -> dict[str, ColumnAnnotation]:
    return {
        a.column_name: a
        for a in s.scalars(
            select(ColumnAnnotation).where(ColumnAnnotation.dataset_id == dataset_id)
        )
    }


def column_views(
    s: Session, dataset_id: uuid.UUID, version_id: uuid.UUID, access: DatasetAccess
) -> list[ColumnView]:
    columns = s.scalars(
        select(DatasetColumn)
        .where(DatasetColumn.version_id == version_id)
        .order_by(DatasetColumn.ordinal)
    ).all()
    profiles = {
        p.column_id: p
        for p in s.scalars(select(ColumnProfile).where(ColumnProfile.version_id == version_id))
    }
    notes = annotations_for(s, dataset_id)
    views = []
    for c in columns:
        note = notes.get(c.name)
        profile = profiles.get(c.id)
        suggestion = profile.details.get("pii_suggestion") if profile is not None else None
        reviewed = note.classification if note is not None else None
        classification = pii.effective_classification(reviewed, suggestion)
        hide = classification is ColumnClassification.PII and not access.can_see_pii
        profile_dict = (
            {f: getattr(profile, f) for f in PROFILE_FIELDS} if profile is not None else None
        )
        if hide and profile_dict is not None:
            profile_dict = _mask_profile(profile_dict)
        views.append(
            ColumnView(
                name=c.name,
                source_name=c.source_name,
                ordinal=c.ordinal,
                physical_type=c.physical_type,
                detected_semantic_type=c.semantic_type,
                semantic_type=(note.semantic_type if note and note.semantic_type else None)
                or c.semantic_type,
                description=note.description if note is not None else None,
                classification=classification,
                classification_reviewed=reviewed is not None,
                pii_suggestion=suggestion,
                masked=hide,
                profile=profile_dict,
            )
        )
    return views


def pii_column_names(views: Iterable[ColumnView]) -> set[str]:
    return {v.name for v in views if v.classification is ColumnClassification.PII}


def mask_issue_samples(
    column_name: str | None, samples: list[dict[str, Any]], pii_columns: set[str]
) -> list[dict[str, Any]]:
    """Hide raw values in quality-issue samples that could contain PII.

    Issues about one column are masked when that column is PII. Issues about
    several columns (a multi-column ``unique`` rule) are masked whenever the
    dataset has any PII column: failing closed is cheaper than a leak.
    """
    if not pii_columns:
        return samples
    if column_name is not None and column_name not in pii_columns:
        return samples
    return [
        {k: (pii.MASK if k in {"value", "key"} and v is not None else v) for k, v in sample.items()}
        for sample in samples
    ]


def effective_pii_columns(s: Session, dataset_id: uuid.UUID, version_id: uuid.UUID) -> set[str]:
    """Columns treated as PII for one version: steward decisions, else detector suggestions."""
    notes = annotations_for(s, dataset_id)
    suggested = {
        name
        for name, details in s.execute(
            select(DatasetColumn.name, ColumnProfile.details)
            .join(ColumnProfile, ColumnProfile.column_id == DatasetColumn.id)
            .where(DatasetColumn.version_id == version_id)
        )
        if details.get("pii_suggestion")
    }
    names = set(s.scalars(select(DatasetColumn.name).where(DatasetColumn.version_id == version_id)))
    return {
        name
        for name in names
        if pii.effective_classification(
            notes[name].classification if name in notes else None,
            name in suggested or None,
        )
        is ColumnClassification.PII
    }
