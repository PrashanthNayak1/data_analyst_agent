"""Upload use case (API side) and dataset read queries.

The API process does only cheap, bounded work: check the file type, stream
the bytes to storage while hashing, record metadata and enqueue a job. All
parsing happens in the worker (docs/architecture/07-security-architecture.md:
"parse in worker, not API"), so a hostile or huge file cannot stall the API.
"""

from __future__ import annotations

import re
import uuid
from dataclasses import dataclass
from pathlib import PurePath
from typing import BinaryIO

from sqlalchemy import func, select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.orm import Session, sessionmaker

from insight_engine.catalog.access import (
    editable_dataset,
    readable_dataset,
    require_steward,
    visible_datasets_clause,
)
from insight_engine.core.errors import (
    ConflictError,
    NotFoundError,
    ValidationFailedError,
)
from insight_engine.core.ids import uuid7
from insight_engine.domain.enums import DatasetVersionStatus, DataSourceKind
from insight_engine.iam.context import SecurityContext
from insight_engine.ingestion.file_checks import FileFormat, format_from_filename, verify_content
from insight_engine.ingestion.naming import normalize_identifier
from insight_engine.ingestion.pipeline import INGEST_JOB_TYPE
from insight_engine.ingestion.storage import FileStorage
from insight_engine.jobs import queue
from insight_engine.persistence.models import (
    AuditEvent,
    Dataset,
    DatasetColumn,
    DatasetVersion,
    DataSource,
)
from insight_engine.persistence.unit_of_work import UnitOfWork

UPLOAD_SOURCE_NAME = "File uploads"
MAX_DATASET_NAME = 200
MAX_SHEET_NAME = 31  # Excel's own limit
_VERSION_TABLE_PATTERN = re.compile(r"^ds_[0-9a-f]{12}_v\d+$")


@dataclass(frozen=True)
class UploadOutcome:
    dataset_id: uuid.UUID
    job_id: uuid.UUID | None
    duplicate_of_version_id: uuid.UUID | None
    job_created: bool


def request_upload(
    session_factory: sessionmaker[Session],
    storage: FileStorage,
    context: SecurityContext,
    *,
    filename: str,
    stream: BinaryIO,
    dataset_name: str,
    sheet: str | None,
    max_bytes: int,
    request_id: str | None = None,
) -> UploadOutcome:
    require_steward(context, "upload data")
    name = dataset_name.strip()
    if not 1 <= len(name) <= MAX_DATASET_NAME:
        raise ValidationFailedError(f"dataset_name must be 1-{MAX_DATASET_NAME} characters.")
    safe_filename = PurePath(filename.replace("\\", "/")).name[:500] or "upload"
    file_format, extension = format_from_filename(safe_filename)
    sheet = (sheet or "").strip() or None
    if sheet is not None:
        if file_format is not FileFormat.XLSX:
            raise ValidationFailedError("sheet can only be given for .xlsx files.")
        if len(sheet) > MAX_SHEET_NAME:
            raise ValidationFailedError(f"sheet names have at most {MAX_SHEET_NAME} characters.")

    stored = storage.save(stream, org_id=context.org_id, extension=extension, max_bytes=max_bytes)
    try:
        verify_content(storage.path_for(stored.key), file_format)
    except ValidationFailedError:
        storage.delete(stored.key)  # same bytes would fail again: nothing else can use it
        raise

    with UnitOfWork(session_factory, context.org_id) as uow:
        s = uow.session
        source_id = _get_or_create_upload_source(s, context)
        dataset = _get_or_create_dataset(s, context, source_id, name)

        duplicate = _current_version_if_same_file(s, dataset, stored.sha256, sheet)
        job_id: uuid.UUID | None = None
        created = False
        if duplicate is None:
            # The key includes the current version: "load this file on top of
            # this state". Re-uploading an older file later is a new request.
            key = (
                f"ingest:{dataset.id}:{dataset.current_version_id or 'none'}:"
                f"{stored.sha256}:{sheet or ''}"
            )
            job_id, created = queue.enqueue(
                s,
                org_id=context.org_id,
                job_type=INGEST_JOB_TYPE,
                idempotency_key=key,
                payload={
                    "dataset_id": str(dataset.id),
                    "storage_key": stored.key,
                    "checksum": stored.sha256,
                    "size_bytes": stored.size_bytes,
                    "filename": safe_filename,
                    "format": file_format.value,
                    "extension": extension,
                    "sheet": sheet,
                    "requested_by": str(context.user_id),
                },
            )
        s.add(
            AuditEvent(
                id=uuid7(),
                org_id=context.org_id,
                actor_user_id=context.user_id,
                action="dataset.upload_requested",
                target_type="dataset",
                target_id=str(dataset.id),
                details={
                    "filename": safe_filename,
                    "size_bytes": stored.size_bytes,
                    "sha256": stored.sha256,
                    "job_id": str(job_id) if job_id else None,
                    "duplicate_of_version_id": str(duplicate) if duplicate else None,
                },
                request_id=request_id,
            )
        )
        return UploadOutcome(
            dataset_id=dataset.id,
            job_id=job_id,
            duplicate_of_version_id=duplicate,
            job_created=created,
        )


def _get_or_create_upload_source(s: Session, context: SecurityContext) -> uuid.UUID:
    s.execute(
        insert(DataSource)
        .values(
            id=uuid7(),
            org_id=context.org_id,
            kind=DataSourceKind.UPLOAD.value,
            name=UPLOAD_SOURCE_NAME,
            created_by=context.user_id,
        )
        .on_conflict_do_nothing(index_elements=[DataSource.org_id, DataSource.name])
    )
    source: DataSource = s.scalars(
        select(DataSource).where(
            DataSource.org_id == context.org_id, DataSource.name == UPLOAD_SOURCE_NAME
        )
    ).one()
    if source.kind != DataSourceKind.UPLOAD.value:
        raise ConflictError(f"A data source named {UPLOAD_SOURCE_NAME!r} already exists.")
    return source.id


def warehouse_view_base(dataset_name: str) -> str:
    base = normalize_identifier(dataset_name, fallback="dataset")
    if _VERSION_TABLE_PATTERN.match(base):  # never shadow a version table's name
        base = f"dataset_{base}"
    return base


def _get_or_create_dataset(
    s: Session, context: SecurityContext, source_id: uuid.UUID, name: str
) -> Dataset:
    existing = _dataset_by_name(s, context.org_id, name)
    if existing is not None:
        # Loading a new version changes the dataset: the ACL must allow editing.
        return editable_dataset(s, context, existing.id, "upload new versions")
    base = warehouse_view_base(name)
    taken = set(
        s.scalars(
            select(Dataset.warehouse_view).where(
                Dataset.org_id == context.org_id, Dataset.warehouse_view.startswith(base)
            )
        )
    )
    view = base
    suffix = 1
    while view in taken:
        suffix += 1
        view = f"{base}_{suffix}"
    inserted = s.scalar(
        insert(Dataset)
        .values(
            id=uuid7(),
            org_id=context.org_id,
            source_id=source_id,
            name=name,
            owner_user_id=context.user_id,
            warehouse_view=view,
        )
        .on_conflict_do_nothing()
        .returning(Dataset.id)
    )
    dataset = _dataset_by_name(s, context.org_id, name)
    if inserted is None and dataset is None:
        # A concurrent upload took the view name; the client can simply retry.
        raise ConflictError("Another upload is creating a similar dataset. Please retry.")
    if dataset is None:  # pragma: no cover - inserted in this transaction
        raise NotFoundError()
    return dataset


def _dataset_by_name(s: Session, org_id: uuid.UUID, name: str) -> Dataset | None:
    return s.scalars(
        select(Dataset).where(Dataset.org_id == org_id, Dataset.name == name)
    ).one_or_none()


def _current_version_if_same_file(
    s: Session, dataset: Dataset, checksum: str, sheet: str | None
) -> uuid.UUID | None:
    if dataset.current_version_id is None:
        return None
    version = s.get(DatasetVersion, dataset.current_version_id)
    if version is None or version.checksum_sha256 != checksum:
        return None
    requested = (version.ingestion_report or {}).get("requested_sheet")
    return version.id if requested == sheet else None


# ----------------------------------------------------------------------------- reads


@dataclass(frozen=True)
class DatasetDetails:
    dataset: Dataset
    current_version: DatasetVersion | None
    columns: list[DatasetColumn]
    version_count: int


def list_datasets(
    session_factory: sessionmaker[Session], context: SecurityContext
) -> list[Dataset]:
    with UnitOfWork(session_factory, context.org_id) as uow:
        return list(
            uow.session.scalars(
                select(Dataset).where(visible_datasets_clause(context)).order_by(Dataset.name)
            )
        )


def get_dataset(
    session_factory: sessionmaker[Session], context: SecurityContext, dataset_id: uuid.UUID
) -> DatasetDetails:
    with UnitOfWork(session_factory, context.org_id) as uow:
        s = uow.session
        # "Not found" is the same answer for "does not exist", "belongs to another
        # organisation" (RLS) and "you have no grant" (dataset ACL).
        dataset = readable_dataset(s, context, dataset_id)
        version = (
            s.get(DatasetVersion, dataset.current_version_id)
            if dataset.current_version_id
            else None
        )
        columns = (
            list(
                s.scalars(
                    select(DatasetColumn)
                    .where(DatasetColumn.version_id == version.id)
                    .order_by(DatasetColumn.ordinal)
                )
            )
            if version is not None
            else []
        )
        count = s.scalar(
            select(func.count())
            .select_from(DatasetVersion)
            .where(
                DatasetVersion.dataset_id == dataset_id,
                DatasetVersion.status == DatasetVersionStatus.READY.value,
            )
        )
        return DatasetDetails(dataset, version, columns, int(count or 0))
