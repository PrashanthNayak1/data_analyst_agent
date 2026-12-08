"""End to end: upload -> job -> worker -> typed warehouse table -> catalog metadata.

These tests also prove the warehouse security model: the application role
cannot read warehouse tables, and each organisation's reader role can only
SELECT from its own schema.
"""

from __future__ import annotations

import datetime as dt
import io
import uuid
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import psycopg
import pytest
from fastapi.testclient import TestClient
from openpyxl import Workbook
from sqlalchemy import Engine, text
from sqlalchemy.exc import ProgrammingError
from sqlalchemy.orm import Session, sessionmaker

from insight_engine.api.app import create_app
from insight_engine.core.config import load_settings
from insight_engine.core.errors import PermissionDeniedError, ValidationFailedError
from insight_engine.domain.enums import OrgRole
from insight_engine.iam.context import SecurityContext
from insight_engine.ingestion.pipeline import INGEST_JOB_TYPE, IngestionPipeline, IngestLimits
from insight_engine.ingestion.service import UploadOutcome, get_dataset, request_upload
from insight_engine.ingestion.storage import LocalFileStorage
from insight_engine.jobs.worker import Worker
from insight_engine.persistence.database import create_session_factory, libpq_url
from tests.db.conftest import APP_URL, INGEST_URL, MIGRATOR_URL, SeededOrg

OrgFactory = Callable[..., SeededOrg]

SALES_CSV = (
    "Order ID,Region,Order Date,Amount,Paid,ZIP\n"
    '1,North,31/01/2026,"$1,200.50",yes,00501\n'
    "2,South,15/02/2026,$80,no,02134\n"
    "3,North,01/03/2026,$15.25,yes,10001\n"
    "4,South,,$0,no,NA\n"
)


@dataclass
class Env:
    factory: sessionmaker[Session]
    storage: LocalFileStorage
    worker: Worker


@pytest.fixture
def env(app_engine: Engine, tmp_path: Path) -> Env:
    factory = create_session_factory(app_engine)
    storage = LocalFileStorage(tmp_path / "storage")
    pipeline = IngestionPipeline(
        factory,
        storage,
        INGEST_URL,
        IngestLimits(max_rows=10_000, max_columns=100, max_malformed_ratio=0.2),
    )
    worker = Worker(factory, {INGEST_JOB_TYPE: pipeline}, worker_id="test-worker")
    return Env(factory, storage, worker)


def context_for(org: SeededOrg, role: OrgRole = OrgRole.ORG_ADMIN) -> SecurityContext:
    return SecurityContext(
        org_id=org.id,
        org_slug=org.slug,
        org_name=f"Org {org.slug}",
        user_id=org.user_id,
        email=org.email,
        role=role,
    )


def upload(
    env: Env,
    context: SecurityContext,
    content: bytes,
    *,
    filename: str = "sales.csv",
    name: str = "Sales Orders",
    sheet: str | None = None,
) -> UploadOutcome:
    return request_upload(
        env.factory,
        env.storage,
        context,
        filename=filename,
        stream=io.BytesIO(content),
        dataset_name=name,
        sheet=sheet,
        max_bytes=10_000_000,
    )


def ingest_query(sql: str, params: tuple[Any, ...] = ()) -> list[tuple[Any, ...]]:
    with psycopg.connect(libpq_url(INGEST_URL)) as conn:
        return conn.execute(sql, params).fetchall()


def job_status(engine: Engine, job_id: uuid.UUID | None) -> Any:
    with engine.connect() as conn:
        return conn.execute(
            text("SELECT status, last_error, result FROM app.jobs WHERE id = :id"), {"id": job_id}
        ).one()


def test_csv_upload_is_loaded_into_a_typed_table(
    env: Env, make_org: OrgFactory, migrator_engine: Engine
) -> None:
    org = make_org(role=OrgRole.ORG_ADMIN)
    context = context_for(org)

    outcome = upload(env, context, SALES_CSV.encode())
    assert outcome.job_created
    assert outcome.duplicate_of_version_id is None
    assert env.worker.run_until_empty() == 1

    job = job_status(migrator_engine, outcome.job_id)
    assert job.status == "succeeded", job.last_error
    schema = f"wh_{org.slug.replace('-', '_')}"
    assert job.result["warehouse_view"] == f"{schema}.sales_orders"
    assert job.result["row_count"] == 4

    details = get_dataset(env.factory, context, outcome.dataset_id)
    assert details.current_version is not None
    assert details.current_version.status == "ready"
    assert details.current_version.row_count == 4
    types = {c.name: (c.physical_type, c.semantic_type) for c in details.columns}
    assert types == {
        "order_id": ("bigint", None),
        "region": ("text", "category"),
        "order_date": ("date", None),
        "amount": ("numeric", "currency"),
        "paid": ("boolean", None),
        "zip": ("text", "identifier"),
    }
    assert [c.source_name for c in details.columns][:3] == ["Order ID", "Region", "Order Date"]
    report = details.current_version.ingestion_report or {}
    assert report["read"]["delimiter"] == ","

    rows = ingest_query(f'SELECT * FROM "{schema}"."sales_orders" ORDER BY order_id')  # noqa: S608
    assert rows[0] == (1, "North", dt.date(2026, 1, 31), pytest.approx(1200.50), True, "00501")
    assert rows[3][2] is None  # empty cell became NULL
    assert rows[3][5] is None  # "NA" became NULL

    table = details.current_version.warehouse_table
    lines = ingest_query(f'SELECT _source_line FROM "{schema}"."{table}" ORDER BY _row_id')  # noqa: S608
    assert [line for (line,) in lines] == [2, 3, 4, 5]


def test_warehouse_privileges(env: Env, make_org: OrgFactory, app_engine: Engine) -> None:
    org = make_org(role=OrgRole.ORG_ADMIN)
    other = make_org(role=OrgRole.ORG_ADMIN)
    upload(env, context_for(org), SALES_CSV.encode())
    upload(env, context_for(other), SALES_CSV.encode())
    assert env.worker.run_until_empty() == 2

    schema = f"wh_{org.slug.replace('-', '_')}"
    other_schema = f"wh_{other.slug.replace('-', '_')}"
    reader, other_reader = f"ie_reader_{schema[3:]}", f"ie_reader_{other_schema[3:]}"

    # The application role has no access to any warehouse schema.
    with app_engine.connect() as conn, pytest.raises(ProgrammingError, match="permission denied"):
        conn.execute(text(f'SELECT * FROM "{schema}"."sales_orders"'))  # noqa: S608

    def privilege(role: str, target: str, kind: str) -> bool:
        ((allowed,),) = ingest_query("SELECT has_table_privilege(%s, %s, %s)", (role, target, kind))
        return bool(allowed)

    view = f"{schema}.sales_orders"
    assert privilege(reader, view, "SELECT")
    assert not privilege(reader, view, "INSERT")
    assert not privilege(reader, view, "DELETE")
    assert not privilege(other_reader, view, "SELECT")  # no cross-tenant reads
    ((usage,),) = ingest_query(
        "SELECT has_schema_privilege(%s, %s, 'USAGE')", (other_reader, schema)
    )
    assert usage is False


def test_duplicate_and_new_version_uploads(
    env: Env, make_org: OrgFactory, migrator_engine: Engine
) -> None:
    org = make_org(role=OrgRole.DATA_STEWARD)
    context = context_for(org, OrgRole.DATA_STEWARD)
    first = upload(env, context, SALES_CSV.encode())
    pending_again = upload(env, context, SALES_CSV.encode())
    assert pending_again.job_id == first.job_id
    assert not pending_again.job_created
    env.worker.run_until_empty()

    duplicate = upload(env, context, SALES_CSV.encode())
    assert duplicate.job_id is None
    details = get_dataset(env.factory, context, first.dataset_id)
    assert details.current_version is not None
    assert duplicate.duplicate_of_version_id == details.current_version.id

    second = upload(env, context, b"Region,Target\nNorth,10\nSouth,20\n")
    assert second.dataset_id == first.dataset_id
    env.worker.run_until_empty()
    assert job_status(migrator_engine, second.job_id).status == "succeeded"

    details = get_dataset(env.factory, context, first.dataset_id)
    assert details.current_version is not None
    assert details.current_version.version_no == 2
    assert details.version_count == 2
    schema = f"wh_{org.slug.replace('-', '_')}"
    rows = ingest_query(f'SELECT * FROM "{schema}"."sales_orders" ORDER BY region')  # noqa: S608
    assert rows == [("North", 10), ("South", 20)]  # the view follows the new version

    # Re-uploading the first file is a new load, not a duplicate of an older version.
    again = upload(env, context, SALES_CSV.encode())
    assert again.job_created


def test_xlsx_upload_with_title_rows_and_sheet(
    env: Env, make_org: OrgFactory, tmp_path: Path
) -> None:
    org = make_org(role=OrgRole.ORG_ADMIN)
    workbook = Workbook()
    workbook.active.title = "Notes"  # type: ignore[union-attr]
    sheet = workbook.create_sheet("Data")
    sheet.append(["Monthly revenue"])
    sheet.append([])
    sheet.append(["Month", "Revenue", "Units"])
    sheet.append([dt.datetime(2026, 1, 1), 1500.25, 10])
    sheet.append([dt.datetime(2026, 2, 1), 900, None])
    path = tmp_path / "book.xlsx"
    workbook.save(path)

    outcome = upload(
        env, context_for(org), path.read_bytes(), filename="book.xlsx", name="Revenue", sheet="Data"
    )
    env.worker.run_until_empty()
    details = get_dataset(env.factory, context_for(org), outcome.dataset_id)
    assert details.current_version is not None, "load failed"
    assert [(c.name, c.physical_type) for c in details.columns] == [
        ("month", "date"),
        ("revenue", "numeric"),
        ("units", "bigint"),
    ]
    report = details.current_version.ingestion_report or {}
    assert (report["read"]["sheet"], report["read"]["header_line"]) == ("Data", 3)


def test_malformed_file_fails_the_job_and_leaves_no_table(
    env: Env, make_org: OrgFactory, migrator_engine: Engine
) -> None:
    org = make_org(role=OrgRole.ORG_ADMIN)
    content = b"a,b\n1,2\n3\n4\n5,6,7,8\n"
    outcome = upload(env, context_for(org), content, name="Broken")
    env.worker.run_until_empty()

    job = job_status(migrator_engine, outcome.job_id)
    assert job.status == "failed"  # permanent: retrying cannot fix the file
    assert "wrong number of fields" in job.last_error
    with migrator_engine.connect() as conn:
        version = conn.execute(
            text("SELECT status, warehouse_table FROM app.dataset_versions WHERE dataset_id = :d"),
            {"d": outcome.dataset_id},
        ).one()
    assert version.status == "failed"
    schema = f"wh_{org.slug.replace('-', '_')}"
    assert ingest_query("SELECT to_regclass(%s)", (f"{schema}.{version.warehouse_table}",)) == [
        (None,)
    ]


def test_upload_permissions_and_validation(env: Env, make_org: OrgFactory) -> None:
    org = make_org(role=OrgRole.ANALYST)
    with pytest.raises(PermissionDeniedError):
        upload(env, context_for(org, OrgRole.ANALYST), SALES_CSV.encode())
    admin = context_for(org, OrgRole.ORG_ADMIN)
    with pytest.raises(ValidationFailedError, match="sheet"):
        upload(env, admin, SALES_CSV.encode(), sheet="Data")
    with pytest.raises(ValidationFailedError, match="not a valid"):
        upload(env, admin, b"not a zip", filename="x.xlsx")
    with pytest.raises(ValidationFailedError, match="dataset_name"):
        upload(env, admin, SALES_CSV.encode(), name="   ")


def test_upload_api_flow(env: Env, make_org: OrgFactory, tmp_path: Path) -> None:
    org = make_org(role=OrgRole.ORG_ADMIN)
    settings = load_settings(
        _env_file=None,
        environment="test",
        database_url=APP_URL,
        migration_database_url=MIGRATOR_URL,
        dev_identity_enabled=True,
        dev_org_slug=org.slug,
        dev_user_email=org.email,
        storage_dir=str(tmp_path / "storage"),  # same root as the worker's storage
    )
    with TestClient(create_app(settings), raise_server_exceptions=False) as client:
        response = client.post(
            "/api/v1/datasets/uploads",
            files={"file": ("sales.csv", SALES_CSV.encode(), "text/csv")},
            data={"dataset_name": "Sales Orders"},
        )
        assert response.status_code == 202, response.text
        body = response.json()
        assert body["status"] == "queued"
        assert response.headers["location"] == f"/api/v1/jobs/{body['job_id']}"

        assert client.get(f"/api/v1/jobs/{body['job_id']}").json()["status"] == "queued"
        env.worker.run_until_empty()
        job = client.get(f"/api/v1/jobs/{body['job_id']}").json()
        assert job["status"] == "succeeded", job

        listed = client.get("/api/v1/datasets").json()
        assert [d["name"] for d in listed] == ["Sales Orders"]
        detail = client.get(f"/api/v1/datasets/{body['dataset_id']}").json()
        assert detail["current_version"]["row_count"] == 4
        assert len(detail["columns"]) == 6

        duplicate = client.post(
            "/api/v1/datasets/uploads",
            files={"file": ("sales.csv", SALES_CSV.encode(), "text/csv")},
            data={"dataset_name": "Sales Orders"},
        )
        assert (duplicate.status_code, duplicate.json()["status"]) == (200, "duplicate")

        bad = client.post(
            "/api/v1/datasets/uploads",
            files={"file": ("run.exe", b"MZ", "application/octet-stream")},
            data={"dataset_name": "x"},
        )
        assert (bad.status_code, bad.json()["code"]) == (422, "validation_failed")
        assert client.get(f"/api/v1/jobs/{uuid.uuid4()}").status_code == 404
        assert client.get(f"/api/v1/datasets/{uuid.uuid4()}").status_code == 404
