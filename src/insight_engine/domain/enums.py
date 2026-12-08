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
