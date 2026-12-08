"""SQLAlchemy models for the ``app`` metadata schema (Phase 2a).

Tenant isolation rule: every tenant-owned table has an ``org_id`` column with
``ON DELETE CASCADE`` to ``organizations`` (deleting an organisation erases all
of its metadata) and a row-level security policy, created in the migration.

Schema reference: docs/architecture/06-database-design.md.
"""

from __future__ import annotations

import uuid
from datetime import datetime
from typing import Any

from sqlalchemy import (
    BigInteger,
    Boolean,
    CheckConstraint,
    DateTime,
    Double,
    ForeignKey,
    Index,
    Integer,
    String,
    Text,
    UniqueConstraint,
    func,
    text,
)
from sqlalchemy.dialects.postgresql import ARRAY, CITEXT, JSONB, UUID
from sqlalchemy.orm import Mapped, mapped_column

from insight_engine.domain.enums import (
    ColumnClassification,
    DatasetPermissionLevel,
    DatasetVersionStatus,
    DataSourceKind,
    JobStatus,
    LineageNodeType,
    OrgRole,
    QualityRuleType,
    QualitySeverity,
    SourceHealth,
    sql_in_list,
)
from insight_engine.persistence.base import Base, TimestampMixin, UUIDPrimaryKeyMixin

ORG_FK = "app.organizations.id"


def org_id_column() -> Mapped[uuid.UUID]:
    return mapped_column(
        UUID(as_uuid=True), ForeignKey(ORG_FK, ondelete="CASCADE"), nullable=False, index=True
    )


# ----------------------------------------------------------------------------- identity


class Organization(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    __tablename__ = "organizations"
    __table_args__ = (
        CheckConstraint("slug ~ '^[a-z0-9][a-z0-9-]{1,48}[a-z0-9]$'", name="slug_format"),
        CheckConstraint(
            "warehouse_schema ~ '^wh_[a-z0-9_]{1,59}$'", name="warehouse_schema_format"
        ),
    )

    slug: Mapped[str] = mapped_column(String(50), unique=True, nullable=False)
    name: Mapped[str] = mapped_column(String(200), nullable=False)
    warehouse_schema: Mapped[str] = mapped_column(String(63), unique=True, nullable=False)
    settings: Mapped[dict[str, Any]] = mapped_column(
        JSONB, nullable=False, server_default=text("'{}'::jsonb")
    )


class User(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    """Users are global (one person may belong to several organisations)."""

    __tablename__ = "users"
    __table_args__ = (CheckConstraint("status IN ('active', 'disabled')", name="status_valid"),)

    email: Mapped[str] = mapped_column(CITEXT, unique=True, nullable=False)
    display_name: Mapped[str | None] = mapped_column(String(200))
    status: Mapped[str] = mapped_column(String(20), nullable=False, server_default="active")
    last_login_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class Membership(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    __tablename__ = "memberships"
    __table_args__ = (
        UniqueConstraint("org_id", "user_id"),
        CheckConstraint(f"role IN ({sql_in_list(OrgRole)})", name="role_valid"),
    )

    org_id: Mapped[uuid.UUID] = org_id_column()
    user_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("app.users.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    role: Mapped[str] = mapped_column(String(30), nullable=False)


# ----------------------------------------------------------------------------- data


class DataSource(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    __tablename__ = "data_sources"
    __table_args__ = (
        UniqueConstraint("org_id", "name"),
        CheckConstraint(f"kind IN ({sql_in_list(DataSourceKind)})", name="kind_valid"),
        CheckConstraint("failure_count >= 0", name="failure_count_non_negative"),
        CheckConstraint(
            f"health_status IN ({sql_in_list(SourceHealth)})", name="health_status_valid"
        ),
    )

    org_id: Mapped[uuid.UUID] = org_id_column()
    kind: Mapped[str] = mapped_column(String(20), nullable=False)
    name: Mapped[str] = mapped_column(String(200), nullable=False)
    # Non-secret connection settings only; credentials are stored encrypted (Phase 3).
    config: Mapped[dict[str, Any]] = mapped_column(
        JSONB, nullable=False, server_default=text("'{}'::jsonb")
    )
    health_status: Mapped[str] = mapped_column(String(20), nullable=False, server_default="unknown")
    last_success_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    # Consecutive failed loads since the last success (reset to 0 on success).
    failure_count: Mapped[int] = mapped_column(Integer, nullable=False, server_default="0")
    last_failure_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    last_error: Mapped[str | None] = mapped_column(Text)
    created_by: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("app.users.id", ondelete="SET NULL")
    )


class Dataset(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    __tablename__ = "datasets"
    __table_args__ = (
        UniqueConstraint("org_id", "name"),
        UniqueConstraint("org_id", "warehouse_view"),
        # Trigram index: fast fuzzy / substring catalog search on names (pg_trgm).
        Index(
            "ix_datasets_name_trgm",
            "name",
            postgresql_using="gin",
            postgresql_ops={"name": "gin_trgm_ops"},
        ),
    )

    org_id: Mapped[uuid.UUID] = org_id_column()
    source_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("app.data_sources.id", ondelete="RESTRICT"),
        nullable=False,
        index=True,
    )
    name: Mapped[str] = mapped_column(String(200), nullable=False)
    description: Mapped[str | None] = mapped_column(Text)
    owner_user_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("app.users.id", ondelete="SET NULL")
    )
    tags: Mapped[list[str]] = mapped_column(
        ARRAY(String(50)), nullable=False, server_default=text("'{}'")
    )
    classification: Mapped[str] = mapped_column(
        String(20), nullable=False, server_default="internal"
    )
    certified: Mapped[bool] = mapped_column(Boolean, nullable=False, server_default="false")
    # Friendly view in the warehouse schema that always points at the current version.
    warehouse_view: Mapped[str] = mapped_column(String(63), nullable=False)
    # Circular reference (dataset -> current version -> dataset): use_alter adds
    # this foreign key after both tables exist.
    current_version_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey(
            "app.dataset_versions.id",
            ondelete="SET NULL",
            use_alter=True,
            name="fk_datasets_current_version_id_dataset_versions",
        ),
    )


class DatasetVersion(UUIDPrimaryKeyMixin, Base):
    """Immutable snapshot of one load of a dataset."""

    __tablename__ = "dataset_versions"
    __table_args__ = (
        UniqueConstraint("dataset_id", "version_no"),
        Index("ix_dataset_versions_dataset_id_checksum", "dataset_id", "checksum_sha256"),
        CheckConstraint(f"status IN ({sql_in_list(DatasetVersionStatus)})", name="status_valid"),
        CheckConstraint("version_no >= 1", name="version_no_positive"),
        CheckConstraint("checksum_sha256 ~ '^[0-9a-f]{64}$'", name="checksum_format"),
    )

    org_id: Mapped[uuid.UUID] = org_id_column()
    dataset_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("app.datasets.id", ondelete="CASCADE"), nullable=False
    )
    version_no: Mapped[int] = mapped_column(Integer, nullable=False)
    status: Mapped[str] = mapped_column(String(20), nullable=False, server_default="pending")
    checksum_sha256: Mapped[str] = mapped_column(String(64), nullable=False)
    warehouse_table: Mapped[str | None] = mapped_column(String(63))
    row_count: Mapped[int | None] = mapped_column(BigInteger)
    column_count: Mapped[int | None] = mapped_column(Integer)
    schema_snapshot: Mapped[dict[str, Any] | None] = mapped_column(JSONB)
    source_filename: Mapped[str | None] = mapped_column(String(500))
    source_format: Mapped[str | None] = mapped_column(String(10))
    malformed_row_count: Mapped[int | None] = mapped_column(BigInteger)
    # How the file was read and typed: encoding, delimiter, sheet, header line,
    # per-column detection details, malformed row samples, warnings.
    ingestion_report: Mapped[dict[str, Any] | None] = mapped_column(JSONB)
    ingestion_job_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("app.jobs.id", ondelete="SET NULL")
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )


class DatasetColumn(UUIDPrimaryKeyMixin, Base):
    __tablename__ = "dataset_columns"
    __table_args__ = (
        UniqueConstraint("version_id", "ordinal"),
        UniqueConstraint("version_id", "name"),
        CheckConstraint("ordinal >= 0", name="ordinal_non_negative"),
    )

    org_id: Mapped[uuid.UUID] = org_id_column()
    version_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("app.dataset_versions.id", ondelete="CASCADE"),
        nullable=False,
    )
    name: Mapped[str] = mapped_column(String(63), nullable=False)
    source_name: Mapped[str] = mapped_column(String(500), nullable=False)
    ordinal: Mapped[int] = mapped_column(Integer, nullable=False)
    physical_type: Mapped[str] = mapped_column(String(50), nullable=False)
    semantic_type: Mapped[str | None] = mapped_column(String(50))
    is_pii: Mapped[bool] = mapped_column(Boolean, nullable=False, server_default="false")
    sensitivity: Mapped[str] = mapped_column(String(20), nullable=False, server_default="internal")
    description: Mapped[str | None] = mapped_column(Text)


# ----------------------------------------------------------------------------- platform


class Job(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    """A unit of background work, claimed by workers with FOR UPDATE SKIP LOCKED (Phase 2b)."""

    __tablename__ = "jobs"
    __table_args__ = (
        UniqueConstraint("org_id", "idempotency_key"),
        Index("ix_jobs_status_run_after", "status", "run_after"),
        CheckConstraint(f"status IN ({sql_in_list(JobStatus)})", name="status_valid"),
        CheckConstraint("attempts >= 0 AND attempts <= max_attempts", name="attempts_bounded"),
    )

    org_id: Mapped[uuid.UUID] = org_id_column()
    type: Mapped[str] = mapped_column(String(50), nullable=False)
    payload: Mapped[dict[str, Any]] = mapped_column(
        JSONB, nullable=False, server_default=text("'{}'::jsonb")
    )
    status: Mapped[str] = mapped_column(String(20), nullable=False, server_default="queued")
    idempotency_key: Mapped[str] = mapped_column(String(200), nullable=False)
    attempts: Mapped[int] = mapped_column(Integer, nullable=False, server_default="0")
    max_attempts: Mapped[int] = mapped_column(Integer, nullable=False, server_default="3")
    run_after: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
    locked_by: Mapped[str | None] = mapped_column(String(100))
    locked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    progress: Mapped[dict[str, Any] | None] = mapped_column(JSONB)
    result: Mapped[dict[str, Any] | None] = mapped_column(JSONB)
    last_error: Mapped[str | None] = mapped_column(Text)
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class AuditEvent(UUIDPrimaryKeyMixin, Base):
    """Append-only security audit trail. The app role may INSERT and SELECT only."""

    __tablename__ = "audit_events"

    org_id: Mapped[uuid.UUID] = org_id_column()
    actor_user_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("app.users.id", ondelete="SET NULL")
    )
    action: Mapped[str] = mapped_column(String(100), nullable=False)
    target_type: Mapped[str | None] = mapped_column(String(50))
    target_id: Mapped[str | None] = mapped_column(String(100))
    details: Mapped[dict[str, Any]] = mapped_column(
        JSONB, nullable=False, server_default=text("'{}'::jsonb")
    )
    request_id: Mapped[str | None] = mapped_column(String(64))
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False, index=True
    )


# ----------------------------------------------------------------------------- quality (2c)


class ColumnProfile(UUIDPrimaryKeyMixin, Base):
    """Statistics for one column of one dataset version, computed in SQL."""

    __tablename__ = "column_profiles"

    org_id: Mapped[uuid.UUID] = org_id_column()
    version_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("app.dataset_versions.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    column_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("app.dataset_columns.id", ondelete="CASCADE"),
        nullable=False,
        unique=True,
    )
    row_count: Mapped[int] = mapped_column(BigInteger, nullable=False)
    null_count: Mapped[int] = mapped_column(BigInteger, nullable=False)
    distinct_count: Mapped[int] = mapped_column(BigInteger, nullable=False)
    # Min/max as text: one column serves numbers, dates and booleans alike.
    min_value: Mapped[str | None] = mapped_column(Text)
    max_value: Mapped[str | None] = mapped_column(Text)
    mean: Mapped[float | None] = mapped_column(Double)
    median: Mapped[float | None] = mapped_column(Double)
    stddev: Mapped[float | None] = mapped_column(Double)
    top_values: Mapped[list[dict[str, Any]]] = mapped_column(
        JSONB, nullable=False, server_default=text("'[]'::jsonb")
    )
    histogram: Mapped[list[dict[str, Any]] | None] = mapped_column(JSONB)
    outliers: Mapped[dict[str, Any] | None] = mapped_column(JSONB)
    # Type-specific extras: quartiles, text lengths, true/false counts.
    details: Mapped[dict[str, Any]] = mapped_column(
        JSONB, nullable=False, server_default=text("'{}'::jsonb")
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )


class QualityRule(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    """A validation rule declared by a data steward for a dataset (all its versions)."""

    __tablename__ = "quality_rules"
    __table_args__ = (
        UniqueConstraint("dataset_id", "name"),
        CheckConstraint(f"rule_type IN ({sql_in_list(QualityRuleType)})", name="rule_type_valid"),
        CheckConstraint(f"severity IN ({sql_in_list(QualitySeverity)})", name="severity_valid"),
    )

    org_id: Mapped[uuid.UUID] = org_id_column()
    dataset_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("app.datasets.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    name: Mapped[str] = mapped_column(String(100), nullable=False)
    rule_type: Mapped[str] = mapped_column(String(30), nullable=False)
    # Validated by quality.rules before it is stored; columns are referenced by name.
    config: Mapped[dict[str, Any]] = mapped_column(JSONB, nullable=False)
    severity: Mapped[str] = mapped_column(String(20), nullable=False)
    enabled: Mapped[bool] = mapped_column(Boolean, nullable=False, server_default="true")
    created_by: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("app.users.id", ondelete="SET NULL")
    )


class QualityReport(UUIDPrimaryKeyMixin, Base):
    """One quality assessment of a dataset version. Re-running creates a new report."""

    __tablename__ = "quality_reports"
    __table_args__ = (
        Index("ix_quality_reports_version_id_created_at", "version_id", "created_at"),
        CheckConstraint("score >= 0 AND score <= 100", name="score_range"),
    )

    org_id: Mapped[uuid.UUID] = org_id_column()
    version_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("app.dataset_versions.id", ondelete="CASCADE"),
        nullable=False,
    )
    score: Mapped[float] = mapped_column(Double, nullable=False)
    passed: Mapped[bool] = mapped_column(Boolean, nullable=False)  # no blocking issues
    blocking_count: Mapped[int] = mapped_column(Integer, nullable=False)
    warning_count: Mapped[int] = mapped_column(Integer, nullable=False)
    info_count: Mapped[int] = mapped_column(Integer, nullable=False)
    # Score components, missing values per column and per period, duplicates.
    summary: Mapped[dict[str, Any]] = mapped_column(JSONB, nullable=False)
    job_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("app.jobs.id", ondelete="SET NULL")
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )


class QualityIssue(UUIDPrimaryKeyMixin, Base):
    __tablename__ = "quality_issues"
    __table_args__ = (
        CheckConstraint(f"severity IN ({sql_in_list(QualitySeverity)})", name="severity_valid"),
        CheckConstraint("violation_count >= 0", name="violation_count_non_negative"),
    )

    org_id: Mapped[uuid.UUID] = org_id_column()
    report_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("app.quality_reports.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    # NULL for built-in checks (duplicates, missingness, outliers, malformed rows).
    rule_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("app.quality_rules.id", ondelete="SET NULL")
    )
    check_type: Mapped[str] = mapped_column(String(50), nullable=False)
    column_name: Mapped[str | None] = mapped_column(String(63))
    severity: Mapped[str] = mapped_column(String(20), nullable=False)
    violation_count: Mapped[int] = mapped_column(BigInteger, nullable=False)
    message: Mapped[str] = mapped_column(Text, nullable=False)
    # Warehouse _row_id and source-file line of up to 10 offending rows.
    samples: Mapped[list[dict[str, Any]]] = mapped_column(
        JSONB, nullable=False, server_default=text("'[]'::jsonb")
    )


# ----------------------------------------------------------------------------- catalog (3a)


class DatasetPermission(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    """A user's access to one dataset. A dataset with no rows here is visible org-wide."""

    __tablename__ = "dataset_permissions"
    __table_args__ = (
        UniqueConstraint("dataset_id", "user_id"),
        CheckConstraint(f"level IN ({sql_in_list(DatasetPermissionLevel)})", name="level_valid"),
    )

    org_id: Mapped[uuid.UUID] = org_id_column()
    dataset_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("app.datasets.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    user_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("app.users.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    level: Mapped[str] = mapped_column(String(20), nullable=False)
    granted_by: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("app.users.id", ondelete="SET NULL")
    )


class ColumnAnnotation(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    """Steward-curated metadata for a column, keyed by name so it survives new versions.

    ``classification`` NULL means "not reviewed yet": PII suggestions stay open
    until a steward decides.
    """

    __tablename__ = "column_annotations"
    __table_args__ = (
        UniqueConstraint("dataset_id", "column_name"),
        CheckConstraint(
            f"classification IN ({sql_in_list(ColumnClassification)})",
            name="classification_valid",
        ),
    )

    org_id: Mapped[uuid.UUID] = org_id_column()
    dataset_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("app.datasets.id", ondelete="CASCADE"), nullable=False
    )
    column_name: Mapped[str] = mapped_column(String(63), nullable=False)
    description: Mapped[str | None] = mapped_column(Text)
    semantic_type: Mapped[str | None] = mapped_column(String(50))
    classification: Mapped[str | None] = mapped_column(String(20))
    updated_by: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("app.users.id", ondelete="SET NULL")
    )


class LineageEdge(UUIDPrimaryKeyMixin, Base):
    """One "from produced/feeds to" edge of the lineage graph (FR-CAT-05).

    Nodes are typed references, not foreign keys, so later phases can add node
    kinds (metric versions, analysis runs, reports) without changing this table.
    """

    __tablename__ = "lineage_edges"
    __table_args__ = (
        UniqueConstraint("from_type", "from_id", "to_type", "to_id", "relation"),
        Index("ix_lineage_edges_to", "to_type", "to_id"),
        CheckConstraint(f"from_type IN ({sql_in_list(LineageNodeType)})", name="from_type_valid"),
        CheckConstraint(f"to_type IN ({sql_in_list(LineageNodeType)})", name="to_type_valid"),
    )

    org_id: Mapped[uuid.UUID] = org_id_column()
    from_type: Mapped[str] = mapped_column(String(30), nullable=False)
    from_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), nullable=False)
    to_type: Mapped[str] = mapped_column(String(30), nullable=False)
    to_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), nullable=False)
    relation: Mapped[str] = mapped_column(String(30), nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )


TENANT_TABLES: tuple[str, ...] = (
    "memberships",
    "data_sources",
    "datasets",
    "dataset_versions",
    "dataset_columns",
    "jobs",
    "audit_events",
    "column_profiles",
    "quality_rules",
    "quality_reports",
    "quality_issues",
    "dataset_permissions",
    "column_annotations",
    "lineage_edges",
)
"""Tables with an org_id column protected by the tenant_isolation RLS policy."""
