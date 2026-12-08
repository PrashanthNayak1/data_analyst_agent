"""PostgreSQL-backed job queue (ADR 0006).

Life cycle of a job::

    queued --claim--> running --success--> succeeded
                         |--retryable error, attempts left--> queued (run_after = now + backoff)
                         |--permanent error or no attempts left--> failed

Why the database and not Redis/RabbitMQ: the job row is inserted in the
*same transaction* as the work that needs it (e.g. the dataset record). If that
transaction rolls back, the job never exists; if it commits, the job is
guaranteed to be there. With a separate broker you can commit the data and
then fail to publish the message (or the reverse).
"""

from __future__ import annotations

import datetime as dt
import json
import uuid
from dataclasses import dataclass
from typing import Any

from sqlalchemy import Row, text
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.orm import Session, sessionmaker

from insight_engine.core.ids import uuid7
from insight_engine.domain.enums import JobStatus
from insight_engine.persistence.models import Job

MAX_BACKOFF_SECONDS = 600


@dataclass(frozen=True)
class ClaimedJob:
    id: uuid.UUID
    org_id: uuid.UUID
    type: str
    payload: dict[str, Any]
    attempts: int
    max_attempts: int


def enqueue(
    session: Session,
    *,
    org_id: uuid.UUID,
    job_type: str,
    payload: dict[str, Any],
    idempotency_key: str,
    max_attempts: int = 3,
) -> tuple[uuid.UUID, bool]:
    """Insert a job unless one with the same idempotency key exists.

    Returns ``(job_id, created)``. A previous job that *failed* or was
    cancelled is reset and queued again (the user is retrying); a job that is
    queued, running or succeeded is returned unchanged.
    """
    statement = (
        insert(Job)
        .values(
            id=uuid7(),
            org_id=org_id,
            type=job_type,
            payload=payload,
            idempotency_key=idempotency_key,
            max_attempts=max_attempts,
        )
        .on_conflict_do_update(
            index_elements=[Job.org_id, Job.idempotency_key],
            set_={
                "status": JobStatus.QUEUED.value,
                "attempts": 0,
                "payload": payload,
                "run_after": text("now()"),
                "last_error": None,
                "finished_at": None,
                "locked_by": None,
                "locked_at": None,
                "updated_at": text("now()"),
            },
            where=Job.status.in_([JobStatus.FAILED.value, JobStatus.CANCELLED.value]),
        )
        # xmax = 0 is PostgreSQL's way of telling "this row was inserted, not updated".
        .returning(Job.id, text("(xmax = 0) AS inserted"))
    )
    row = session.execute(statement).one_or_none()
    if row is not None:
        return row.id, True
    existing: uuid.UUID = session.execute(
        text("SELECT id FROM app.jobs WHERE org_id = :org AND idempotency_key = :key"),
        {"org": org_id, "key": idempotency_key},
    ).scalar_one()
    return existing, False


def claim(
    session_factory: sessionmaker[Session],
    *,
    worker_id: str,
    job_types: list[str],
    lease_seconds: int,
) -> ClaimedJob | None:
    """Atomically claim the next runnable job of the given types (any organisation)."""
    with session_factory() as session, session.begin():
        row: Row[Any] | None = session.execute(
            text(
                "SELECT id, org_id, type, payload, attempts, max_attempts "
                "FROM app.claim_job(:worker, :types, :lease)"
            ),
            {"worker": worker_id, "types": job_types, "lease": lease_seconds},
        ).one_or_none()
    if row is None:
        return None
    return ClaimedJob(
        id=row.id,
        org_id=row.org_id,
        type=row.type,
        payload=row.payload,
        attempts=row.attempts,
        max_attempts=row.max_attempts,
    )


def mark_succeeded(session: Session, job_id: uuid.UUID, result: dict[str, Any]) -> None:
    session.execute(
        text(
            "UPDATE app.jobs SET status = 'succeeded', result = CAST(:result AS jsonb), "
            "finished_at = now(), updated_at = now(), locked_by = NULL, locked_at = NULL, "
            "last_error = NULL WHERE id = :id"
        ),
        {"id": job_id, "result": _json(result)},
    )


def mark_failed(session: Session, job: ClaimedJob, error: str, *, retryable: bool) -> JobStatus:
    """Record a failure; requeue with exponential backoff if a retry is allowed."""
    if retryable and job.attempts < job.max_attempts:
        delay = backoff_seconds(job.attempts)
        session.execute(
            text(
                "UPDATE app.jobs SET status = 'queued', last_error = :error, "
                "run_after = now() + make_interval(secs => :delay), "
                "locked_by = NULL, locked_at = NULL, updated_at = now() WHERE id = :id"
            ),
            {"id": job.id, "error": error[:4000], "delay": delay},
        )
        return JobStatus.QUEUED
    session.execute(
        text(
            "UPDATE app.jobs SET status = 'failed', last_error = :error, finished_at = now(), "
            "locked_by = NULL, locked_at = NULL, updated_at = now() WHERE id = :id"
        ),
        {"id": job.id, "error": error[:4000]},
    )
    return JobStatus.FAILED


def update_progress(session: Session, job_id: uuid.UUID, progress: dict[str, Any]) -> None:
    session.execute(
        text("UPDATE app.jobs SET progress = CAST(:p AS jsonb), updated_at = now() WHERE id = :id"),
        {"id": job_id, "p": _json(progress)},
    )


def get_job(session: Session, job_id: uuid.UUID) -> Job | None:
    """Read one job. Row-level security limits this to the session's organisation."""
    return session.get(Job, job_id)


def backoff_seconds(attempt: int) -> int:
    """10 s, 20 s, 40 s, ... capped: gives transient problems time to clear."""
    return int(min(MAX_BACKOFF_SECONDS, 10 * 2 ** max(attempt - 1, 0)))


def _json(value: dict[str, Any]) -> str:
    return json.dumps(value, default=_json_default)


def _json_default(value: object) -> str:
    if isinstance(value, uuid.UUID | dt.date | dt.datetime):
        return str(value)
    raise TypeError(f"not JSON serialisable: {type(value).__name__}")
