"""The ``ingest_file`` job: stored file -> typed warehouse table -> catalog metadata.

Steps (each is safe to repeat if the job is retried):

1. verify the stored file still has the checksum recorded at upload;
2. reserve a dataset version (or reuse the one from a previous attempt);
3. **pass 1** - read every row: count malformed rows, detect column types;
4. **pass 2** - read again, convert values, COPY into a new version table;
5. compute statistics for text columns (category / identifier / free text);
6. commit metadata: version ``ready``, columns, report, current version;
7. point the dataset's friendly view at the new table.

Two connections are used on purpose: catalog metadata goes through ``ie_app``
(row-level security, tenant context), warehouse DDL/COPY through ``ie_ingest``
(owner of the warehouse schemas). They are separate transactions, so the
order matters: the table is committed before the metadata that points to it,
and a failure after the table exists drops it again.
"""

from __future__ import annotations

import uuid
from collections.abc import Iterator
from dataclasses import asdict, dataclass
from typing import Any

import psycopg
from sqlalchemy import func, select
from sqlalchemy.orm import Session, sessionmaker

from insight_engine.catalog.lineage import (
    add_lineage_edge,
    record_source_failure,
    record_source_success,
)
from insight_engine.core.errors import DataQualityError, NotFoundError
from insight_engine.core.ids import uuid7
from insight_engine.core.logging import get_logger
from insight_engine.domain.enums import DatasetVersionStatus, LineageNodeType
from insight_engine.ingestion import warehouse
from insight_engine.ingestion.file_checks import FileFormat
from insight_engine.ingestion.naming import column_names, dataset_table_name
from insight_engine.ingestion.readers import CsvReader, TabularReader, XlsxReader
from insight_engine.ingestion.storage import FileStorage, sha256_of
from insight_engine.ingestion.type_detection import (
    ColumnTypeDetector,
    PhysicalType,
    TypeResult,
    classify_text_column,
    converter_for,
)
from insight_engine.jobs import queue
from insight_engine.jobs.queue import ClaimedJob
from insight_engine.persistence.database import libpq_url
from insight_engine.persistence.models import (
    AuditEvent,
    Dataset,
    DatasetColumn,
    DatasetVersion,
    Organization,
)
from insight_engine.persistence.unit_of_work import UnitOfWork
from insight_engine.quality.service import enqueue_assessment

INGEST_JOB_TYPE = "ingest_file"
MAX_MALFORMED_SAMPLES = 10
INGEST_STATEMENT_TIMEOUT_MS = 30 * 60 * 1000  # bulk loads legitimately take minutes

log = get_logger(__name__)


@dataclass(frozen=True)
class IngestLimits:
    max_rows: int
    max_columns: int
    max_malformed_ratio: float


@dataclass
class ScanResult:
    """Outcome of pass 1."""

    header: list[str]
    names: list[str]
    types: list[TypeResult]
    row_count: int
    malformed_count: int
    malformed_samples: list[dict[str, int]]


@dataclass(frozen=True)
class _Target:
    version_id: uuid.UUID
    version_no: int
    schema: str
    table: str
    view: str
    already_ready: bool


def open_reader(
    path: Any, file_format: FileFormat, *, extension: str, sheet: str | None
) -> TabularReader:
    if file_format is FileFormat.XLSX:
        return XlsxReader(path, sheet=sheet)
    return CsvReader(path, tab_hint=extension == "tsv")


def fit_row(cells: list[str], width: int, *, pad_short: bool) -> list[str] | None:
    """Return the row with exactly ``width`` cells, or None if it is malformed.

    Trailing empty cells beyond the header ("a,b,c,,") are harmless and
    removed. Short rows are malformed in CSV (a field is missing - we cannot
    know which), but normal in spreadsheets (blank cells at the end).
    """
    end = len(cells)
    while end > width and not cells[end - 1].strip():
        end -= 1
    if end == width:
        return cells[:end]
    if end < width and pad_short:
        return cells[:end] + [""] * (width - end)
    return None


def scan(reader: TabularReader, file_format: FileFormat, limits: IngestLimits) -> ScanResult:
    """Pass 1: validate the shape and detect a type for every column."""
    header = list(reader.header)
    while header and not header[-1].strip():
        header.pop()
    width = len(header)
    if width == 0:
        raise DataQualityError("The header row is empty.")
    if width > limits.max_columns:
        raise DataQualityError(f"The file has {width} columns; the limit is {limits.max_columns}.")

    pad_short = file_format is FileFormat.XLSX
    detectors = [ColumnTypeDetector() for _ in range(width)]
    rows = malformed = 0
    samples: list[dict[str, int]] = []
    for line, cells in reader.rows():
        row = fit_row(cells, width, pad_short=pad_short)
        if row is None:
            malformed += 1
            if len(samples) < MAX_MALFORMED_SAMPLES:
                samples.append({"line": line, "fields": len(cells), "expected": width})
            continue
        rows += 1
        if rows > limits.max_rows:
            raise DataQualityError(f"The file has more than {limits.max_rows:,} data rows.")
        for detector, value in zip(detectors, row, strict=True):
            detector.observe(value)

    if rows == 0:
        raise DataQualityError("The file contains a header but no valid data rows.")
    ratio = malformed / (rows + malformed)
    if ratio > limits.max_malformed_ratio:
        lines = ", ".join(str(s["line"]) for s in samples[:5])
        raise DataQualityError(
            f"{malformed} of {rows + malformed} rows ({ratio:.1%}) have the wrong number of "
            f"fields (first at lines {lines}). Check the delimiter and quoting."
        )
    return ScanResult(
        header=header,
        names=column_names(header),
        types=[d.result() for d in detectors],
        row_count=rows,
        malformed_count=malformed,
        malformed_samples=samples,
    )


def converted_rows(
    reader: TabularReader, file_format: FileFormat, types: list[TypeResult]
) -> Iterator[tuple[object, ...]]:
    """Pass 2: the same rows pass 1 accepted, as (source_line, *canonical values)."""
    converters = [converter_for(t) for t in types]
    width = len(types)
    pad_short = file_format is FileFormat.XLSX
    for line, cells in reader.rows():
        row = fit_row(cells, width, pad_short=pad_short)
        if row is None:
            continue
        yield (line, *(convert(v) for convert, v in zip(converters, row, strict=True)))


class IngestionPipeline:
    """Job handler for ``ingest_file``. Instantiated once per worker process."""

    def __init__(
        self,
        session_factory: sessionmaker[Session],
        storage: FileStorage,
        ingest_database_url: str,
        limits: IngestLimits,
    ) -> None:
        self._session_factory = session_factory
        self._storage = storage
        self._ingest_url = libpq_url(ingest_database_url)
        self._limits = limits

    def _connect(self) -> psycopg.Connection:
        return psycopg.connect(
            self._ingest_url,
            options=f"-c statement_timeout={INGEST_STATEMENT_TIMEOUT_MS}",
            application_name="insight_engine_ingest",
            connect_timeout=5,
        )

    # ------------------------------------------------------------------ handler
    def __call__(self, job: ClaimedJob) -> dict[str, Any]:
        payload = job.payload
        dataset_id = uuid.UUID(payload["dataset_id"])
        file_format = FileFormat(payload["format"])
        sheet: str | None = payload.get("sheet")

        path = self._storage.path_for(payload["storage_key"])
        if not path.exists() or sha256_of(path) != payload["checksum"]:
            raise DataQualityError("The stored upload is missing or was modified; upload it again.")

        target = self._reserve_version(job, dataset_id, payload)
        if target.already_ready:  # a previous attempt finished everything but the job update
            self._swap_view_if_current(job.org_id, dataset_id, target)
            return self._result(dataset_id, target)

        table_created = False
        try:
            reader = open_reader(path, file_format, extension=payload["extension"], sheet=sheet)
            result = scan(reader, file_format, self._limits)
            self._progress(job, {"stage": "loading", "rows": result.row_count})

            columns = [
                warehouse.WarehouseColumn(name, t.postgres_type)
                for name, t in zip(result.names, result.types, strict=True)
            ]
            with self._connect() as conn:  # commits on success, rolls back on error
                warehouse.ensure_org_warehouse(conn, target.schema)
                warehouse.create_version_table(conn, target.schema, target.table, columns)
                table_created = True
                loaded = warehouse.copy_rows(
                    conn,
                    target.schema,
                    target.table,
                    result.names,
                    converted_rows(reader, file_format, result.types),
                )
                text_columns = [
                    name
                    for name, t in zip(result.names, result.types, strict=True)
                    if t.physical_type is PhysicalType.TEXT and t.semantic_type is None
                ]
                stats = warehouse.text_column_stats(conn, target.schema, target.table, text_columns)
            if loaded != result.row_count:  # the file changed between passes?
                raise DataQualityError(
                    "The file produced a different number of rows on the second read."
                )
            for name, t in zip(result.names, result.types, strict=True):
                if name in stats:
                    s = stats[name]
                    t.semantic_type = classify_text_column(
                        non_null=s.non_null,
                        distinct=s.distinct,
                        has_whitespace=s.has_whitespace,
                        max_length=s.max_length,
                    )

            report = self._report(reader, result, payload)
            self._commit_metadata(job, dataset_id, target, result, report)
            self._swap_view_if_current(job.org_id, dataset_id, target)
        except Exception as exc:
            self._mark_version_failed(job.org_id, target.version_id, exc)
            if table_created:
                self._drop_table_quietly(target)
            raise
        return self._result(
            dataset_id, target, rows=result.row_count, malformed=result.malformed_count
        )

    # ----------------------------------------------------------------- metadata
    def _reserve_version(
        self, job: ClaimedJob, dataset_id: uuid.UUID, payload: dict[str, Any]
    ) -> _Target:
        with UnitOfWork(self._session_factory, job.org_id) as uow:
            s = uow.session
            # Row lock: two loads of the same dataset get distinct version numbers.
            dataset = s.scalars(
                select(Dataset).where(Dataset.id == dataset_id).with_for_update()
            ).one_or_none()
            if dataset is None:
                raise NotFoundError("The dataset no longer exists.")
            schema = s.scalars(
                select(Organization.warehouse_schema).where(Organization.id == job.org_id)
            ).one()
            version = s.scalars(
                select(DatasetVersion).where(DatasetVersion.ingestion_job_id == job.id)
            ).one_or_none()
            if version is None:
                latest = s.scalar(
                    select(func.max(DatasetVersion.version_no)).where(
                        DatasetVersion.dataset_id == dataset_id
                    )
                )
                version_no = (latest or 0) + 1
                version = DatasetVersion(
                    id=uuid7(),
                    org_id=job.org_id,
                    dataset_id=dataset_id,
                    version_no=version_no,
                    status=DatasetVersionStatus.PENDING.value,
                    checksum_sha256=payload["checksum"],
                    warehouse_table=dataset_table_name(dataset_id, version_no),
                    source_filename=payload["filename"],
                    source_format=payload["format"],
                    ingestion_job_id=job.id,
                )
                s.add(version)
            already_ready = version.status == DatasetVersionStatus.READY.value
            if not already_ready:
                version.status = DatasetVersionStatus.PENDING.value
            return _Target(
                version_id=version.id,
                version_no=version.version_no,
                schema=schema,
                table=version.warehouse_table or dataset_table_name(dataset_id, version.version_no),
                view=dataset.warehouse_view,
                already_ready=already_ready,
            )

    def _commit_metadata(
        self,
        job: ClaimedJob,
        dataset_id: uuid.UUID,
        target: _Target,
        result: ScanResult,
        report: dict[str, Any],
    ) -> None:
        with UnitOfWork(self._session_factory, job.org_id) as uow:
            s = uow.session
            version = s.get_one(DatasetVersion, target.version_id)
            version.status = DatasetVersionStatus.READY.value
            version.row_count = result.row_count
            version.column_count = len(result.names)
            version.malformed_row_count = result.malformed_count
            version.ingestion_report = report
            version.schema_snapshot = {
                "columns": [
                    {"name": n, "type": t.postgres_type}
                    for n, t in zip(result.names, result.types, strict=True)
                ]
            }
            s.add_all(
                DatasetColumn(
                    id=uuid7(),
                    org_id=job.org_id,
                    version_id=target.version_id,
                    name=name,
                    source_name=(raw or name)[:500],
                    ordinal=ordinal,
                    physical_type=t.postgres_type,
                    semantic_type=t.semantic_type,
                )
                for ordinal, (name, raw, t) in enumerate(
                    zip(result.names, result.header, result.types, strict=True)
                )
            )
            dataset = s.scalars(
                select(Dataset).where(Dataset.id == dataset_id).with_for_update()
            ).one()
            # Loads can finish out of order; only a newer version becomes current.
            current_no = None
            if dataset.current_version_id is not None:
                current_no = s.scalar(
                    select(DatasetVersion.version_no).where(
                        DatasetVersion.id == dataset.current_version_id
                    )
                )
            if current_no is None or target.version_no > current_no:
                dataset.current_version_id = target.version_id
                # Certification vouches for reviewed data; new data must be reviewed again.
                dataset.certified = False
            # Same transaction: a ready version always gets a quality assessment,
            # its lineage edge and the source's health update.
            enqueue_assessment(s, job.org_id, target.version_id, manual=False)
            add_lineage_edge(
                s,
                job.org_id,
                (LineageNodeType.DATA_SOURCE, dataset.source_id),
                (LineageNodeType.DATASET_VERSION, target.version_id),
                "loaded_into",
            )
            record_source_success(s, dataset.source_id)
            s.add(
                AuditEvent(
                    id=uuid7(),
                    org_id=job.org_id,
                    actor_user_id=_uuid_or_none(job.payload.get("requested_by")),
                    action="dataset.version_loaded",
                    target_type="dataset",
                    target_id=str(dataset_id),
                    details={
                        "version_id": str(target.version_id),
                        "version_no": target.version_no,
                        "rows": result.row_count,
                        "malformed_rows": result.malformed_count,
                        "job_id": str(job.id),
                    },
                )
            )

    def _swap_view_if_current(
        self, org_id: uuid.UUID, dataset_id: uuid.UUID, target: _Target
    ) -> None:
        with UnitOfWork(self._session_factory, org_id) as uow:
            s = uow.session
            current = s.scalar(select(Dataset.current_version_id).where(Dataset.id == dataset_id))
            names = list(
                s.scalars(
                    select(DatasetColumn.name)
                    .where(DatasetColumn.version_id == target.version_id)
                    .order_by(DatasetColumn.ordinal)
                )
            )
        if current != target.version_id:
            return
        with self._connect() as conn:
            warehouse.replace_view(conn, target.schema, target.view, target.table, names)

    def _mark_version_failed(
        self, org_id: uuid.UUID, version_id: uuid.UUID, error: BaseException
    ) -> None:
        try:
            with UnitOfWork(self._session_factory, org_id) as uow:
                version = uow.session.get(DatasetVersion, version_id)
                if version is not None and version.status != DatasetVersionStatus.READY.value:
                    version.status = DatasetVersionStatus.FAILED.value
                    dataset = uow.session.get(Dataset, version.dataset_id)
                    if dataset is not None:
                        record_source_failure(uow.session, dataset.source_id, error)
        except Exception:  # cleanup must never hide the original error
            log.exception("version_cleanup_failed", version_id=str(version_id))

    def _drop_table_quietly(self, target: _Target) -> None:
        try:
            with self._connect() as conn:
                warehouse.drop_table(conn, target.schema, target.table)
        except Exception:
            log.exception("table_cleanup_failed", table=target.table)

    def _progress(self, job: ClaimedJob, progress: dict[str, Any]) -> None:
        with UnitOfWork(self._session_factory, job.org_id) as uow:
            queue.update_progress(uow.session, job.id, progress)

    # ------------------------------------------------------------------ helpers
    @staticmethod
    def _report(
        reader: TabularReader, result: ScanResult, payload: dict[str, Any]
    ) -> dict[str, Any]:
        warnings = [
            f"{name}: {warning}"
            for name, t in zip(result.names, result.types, strict=True)
            for warning in t.warnings
        ]
        if result.malformed_count:
            warnings.append(f"{result.malformed_count} malformed rows were skipped")
        return {
            "read": asdict(reader.details),
            "requested_sheet": payload.get("sheet"),
            "size_bytes": payload.get("size_bytes"),
            "columns": [
                {"name": name, "source_name": raw, **t.as_dict()}
                for name, raw, t in zip(result.names, result.header, result.types, strict=True)
            ],
            "malformed": {
                "count": result.malformed_count,
                "samples": result.malformed_samples,
            },
            "warnings": warnings,
        }

    @staticmethod
    def _result(
        dataset_id: uuid.UUID,
        target: _Target,
        *,
        rows: int | None = None,
        malformed: int | None = None,
    ) -> dict[str, Any]:
        return {
            "dataset_id": str(dataset_id),
            "version_id": str(target.version_id),
            "version_no": target.version_no,
            "warehouse_table": f"{target.schema}.{target.table}",
            "warehouse_view": f"{target.schema}.{target.view}",
            "row_count": rows,
            "malformed_row_count": malformed,
        }


def _uuid_or_none(value: object) -> uuid.UUID | None:
    return uuid.UUID(str(value)) if value else None
