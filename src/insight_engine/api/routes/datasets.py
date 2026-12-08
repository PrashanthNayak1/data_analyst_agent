"""Dataset upload and catalog read endpoints, plus job status.

``POST /api/v1/datasets/uploads`` returns **202 Accepted**: the file is stored
and a job is queued, but nothing has been parsed yet. The client polls
``GET /api/v1/jobs/{job_id}`` until the job is ``succeeded`` or ``failed``.
This is the standard pattern for work that takes longer than an HTTP request
should (asynchronous request-reply).
"""

from __future__ import annotations

import uuid
from datetime import datetime
from typing import Annotated, Any

from fastapi import APIRouter, Depends, File, Form, Request, Response, UploadFile, status
from pydantic import BaseModel

from insight_engine.api.dependencies import (
    SecurityContextDep,
    SessionFactoryDep,
    get_settings_from_app,
)
from insight_engine.catalog.access import ensure_job_visible
from insight_engine.core.config import Settings
from insight_engine.core.errors import NotFoundError
from insight_engine.ingestion import service
from insight_engine.ingestion.storage import FileStorage
from insight_engine.jobs import queue
from insight_engine.persistence.unit_of_work import UnitOfWork

router = APIRouter(prefix="/api/v1", tags=["datasets"])


def get_storage(request: Request) -> FileStorage:
    storage: FileStorage = request.app.state.storage
    return storage


StorageDep = Annotated[FileStorage, Depends(get_storage)]
SettingsDep = Annotated[Settings, Depends(get_settings_from_app)]


class UploadResponse(BaseModel):
    dataset_id: uuid.UUID
    job_id: uuid.UUID | None
    status: str  # "queued" | "already_queued" | "duplicate"
    duplicate_of_version_id: uuid.UUID | None = None


class JobResponse(BaseModel):
    id: uuid.UUID
    type: str
    status: str
    attempts: int
    max_attempts: int
    progress: dict[str, Any] | None
    result: dict[str, Any] | None
    error: str | None
    created_at: datetime
    finished_at: datetime | None


class DatasetSummary(BaseModel):
    id: uuid.UUID
    name: str
    warehouse_view: str
    certified: bool
    current_version_id: uuid.UUID | None
    created_at: datetime


class ColumnOut(BaseModel):
    name: str
    source_name: str
    ordinal: int
    physical_type: str
    semantic_type: str | None


class VersionOut(BaseModel):
    id: uuid.UUID
    version_no: int
    status: str
    row_count: int | None
    column_count: int | None
    malformed_row_count: int | None
    source_filename: str | None
    source_format: str | None
    created_at: datetime
    ingestion_report: dict[str, Any] | None


class DatasetDetail(DatasetSummary):
    ready_version_count: int
    current_version: VersionOut | None
    columns: list[ColumnOut]


@router.post(
    "/datasets/uploads",
    response_model=UploadResponse,
    status_code=status.HTTP_202_ACCEPTED,
)
def upload_dataset(
    request: Request,
    response: Response,
    context: SecurityContextDep,
    session_factory: SessionFactoryDep,
    storage: StorageDep,
    settings: SettingsDep,
    file: Annotated[UploadFile, File(description="CSV, TSV or XLSX file")],
    dataset_name: Annotated[str, Form(max_length=200)],
    sheet: Annotated[str | None, Form(max_length=31)] = None,
) -> UploadResponse:
    outcome = service.request_upload(
        session_factory,
        storage,
        context,
        filename=file.filename or "upload",
        stream=file.file,
        dataset_name=dataset_name,
        sheet=sheet,
        max_bytes=settings.max_upload_bytes,
        request_id=getattr(request.state, "request_id", None),
    )
    if outcome.duplicate_of_version_id is not None:
        # Nothing new to do: the current version already holds exactly this file.
        response.status_code = status.HTTP_200_OK
        return UploadResponse(
            dataset_id=outcome.dataset_id,
            job_id=None,
            status="duplicate",
            duplicate_of_version_id=outcome.duplicate_of_version_id,
        )
    if outcome.job_id is not None:
        response.headers["Location"] = f"/api/v1/jobs/{outcome.job_id}"
    return UploadResponse(
        dataset_id=outcome.dataset_id,
        job_id=outcome.job_id,
        status="queued" if outcome.job_created else "already_queued",
    )


@router.get("/jobs/{job_id}", response_model=JobResponse)
def get_job(
    job_id: uuid.UUID, context: SecurityContextDep, session_factory: SessionFactoryDep
) -> JobResponse:
    with UnitOfWork(session_factory, context.org_id) as uow:
        job = queue.get_job(uow.session, job_id)
        if job is None:
            raise NotFoundError("Job not found.")
        ensure_job_visible(uow.session, context, job.payload)
        return JobResponse(
            id=job.id,
            type=job.type,
            status=job.status,
            attempts=job.attempts,
            max_attempts=job.max_attempts,
            progress=job.progress,
            result=job.result,
            error=job.last_error,
            created_at=job.created_at,
            finished_at=job.finished_at,
        )


@router.get("/datasets", response_model=list[DatasetSummary])
def list_datasets(
    context: SecurityContextDep, session_factory: SessionFactoryDep
) -> list[DatasetSummary]:
    return [
        DatasetSummary(
            id=d.id,
            name=d.name,
            warehouse_view=d.warehouse_view,
            certified=d.certified,
            current_version_id=d.current_version_id,
            created_at=d.created_at,
        )
        for d in service.list_datasets(session_factory, context)
    ]


@router.get("/datasets/{dataset_id}", response_model=DatasetDetail)
def get_dataset(
    dataset_id: uuid.UUID, context: SecurityContextDep, session_factory: SessionFactoryDep
) -> DatasetDetail:
    details = service.get_dataset(session_factory, context, dataset_id)
    d, v = details.dataset, details.current_version
    return DatasetDetail(
        id=d.id,
        name=d.name,
        warehouse_view=d.warehouse_view,
        certified=d.certified,
        current_version_id=d.current_version_id,
        created_at=d.created_at,
        ready_version_count=details.version_count,
        current_version=(
            VersionOut(
                id=v.id,
                version_no=v.version_no,
                status=v.status,
                row_count=v.row_count,
                column_count=v.column_count,
                malformed_row_count=v.malformed_row_count,
                source_filename=v.source_filename,
                source_format=v.source_format,
                created_at=v.created_at,
                ingestion_report=v.ingestion_report,
            )
            if v is not None
            else None
        ),
        columns=[
            ColumnOut(
                name=c.name,
                source_name=c.source_name,
                ordinal=c.ordinal,
                physical_type=c.physical_type,
                semantic_type=c.semantic_type,
            )
            for c in details.columns
        ],
    )
