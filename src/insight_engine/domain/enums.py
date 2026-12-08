"""Enumerations shared across modules (pure Python, no framework imports)."""

from __future__ import annotations

from enum import StrEnum


class OrgRole(StrEnum):
    """Organisation roles (permission matrix: docs/architecture/07-security-architecture.md)."""

    ORG_ADMIN = "org_admin"
    DATA_STEWARD = "data_steward"
    ANALYST = "analyst"
    VIEWER = "viewer"


class DataSourceKind(StrEnum):
    UPLOAD = "upload"
    POSTGRES = "postgres"
    REST = "rest"


class DatasetVersionStatus(StrEnum):
    PENDING = "pending"
    READY = "ready"
    FAILED = "failed"


class JobStatus(StrEnum):
    QUEUED = "queued"
    RUNNING = "running"
    SUCCEEDED = "succeeded"
    FAILED = "failed"
    CANCELLED = "cancelled"


def sql_in_list(enum_cls: type[StrEnum]) -> str:
    """Render enum values for a SQL CHECK constraint: ``'a', 'b', 'c'``."""
    return ", ".join(f"'{member.value}'" for member in enum_cls)


class QualityRuleType(StrEnum):
    NOT_NULL = "not_null"
    RANGE = "range"
    ALLOWED_VALUES = "allowed_values"
    REGEX = "regex"
    UNIQUE = "unique"
    FRESHNESS = "freshness"
    REFERENTIAL = "referential"


class QualitySeverity(StrEnum):
    """blocking: the version cannot be certified; warning: shown as a caveat; info: FYI."""

    BLOCKING = "blocking"
    WARNING = "warning"
    INFO = "info"


class DatasetPermissionLevel(StrEnum):
    """Per-dataset access (FR-CAT-06). Each level includes the ones before it."""

    READER = "reader"
    EDITOR = "editor"
    OWNER = "owner"


class ColumnClassification(StrEnum):
    """How sensitive a column's values are. ``pii`` values are masked for non-stewards."""

    PUBLIC = "public"
    INTERNAL = "internal"
    SENSITIVE = "sensitive"
    PII = "pii"


class SourceHealth(StrEnum):
    UNKNOWN = "unknown"
    HEALTHY = "healthy"
    FAILING = "failing"


class LineageNodeType(StrEnum):
    """Kinds of node in the lineage graph. Later phases add analysis runs and reports."""

    DATA_SOURCE = "data_source"
    DATASET_VERSION = "dataset_version"
    QUALITY_REPORT = "quality_report"
    METRIC_VERSION = "metric_version"  # Phase 3c: inputs of evidence
    EVIDENCE = "evidence"


class QueryStatus(StrEnum):
    """Outcome of one analytical query, as recorded in ``query_audit``."""

    SUCCEEDED = "succeeded"
    REJECTED = "rejected"  # refused before reaching the database (validation, permissions)
    FAILED = "failed"  # the database returned an error (timeout, missing table...)


class TimeGrain(StrEnum):
    DAY = "day"
    WEEK = "week"
    MONTH = "month"
    QUARTER = "quarter"  # fiscal quarter when the organisation's fiscal year is shifted
    YEAR = "year"  # fiscal year likewise


class EvidenceKind(StrEnum):
    """What produced an evidence record (D-25)."""

    QUERY = "query"  # a semantic query answered directly
    TOOL = "tool"  # an analytical tool applied to a query result


class LLMCallStatus(StrEnum):
    """Outcome of one call to an LLM provider, as recorded in ``llm_usage``."""

    SUCCEEDED = "succeeded"
    INVALID_OUTPUT = "invalid_output"  # answered, but the answer failed validation
    FAILED = "failed"  # no usable answer (error, timeout, refusal)
