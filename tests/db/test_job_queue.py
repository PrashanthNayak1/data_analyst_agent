"""The PostgreSQL job queue: idempotency, SKIP LOCKED claiming, retries, leases, worker."""

from __future__ import annotations

import uuid
from collections.abc import Callable
from typing import Any

import pytest
from sqlalchemy import Engine, text
from sqlalchemy.orm import Session, sessionmaker

from insight_engine.core.errors import DataQualityError
from insight_engine.jobs import queue
from insight_engine.jobs.queue import ClaimedJob
from insight_engine.jobs.worker import Worker
from insight_engine.persistence.database import create_session_factory
from insight_engine.persistence.unit_of_work import UnitOfWork
from tests.db.conftest import SeededOrg

OrgFactory = Callable[..., SeededOrg]


@pytest.fixture
def factory(app_engine: Engine) -> sessionmaker[Session]:
    return create_session_factory(app_engine)


@pytest.fixture
def job_type() -> str:
    # Claiming works across organisations; a unique type per test keeps tests independent.
    return f"test_{uuid.uuid4().hex[:10]}"


def enqueue(
    factory: sessionmaker[Session], org: SeededOrg, job_type: str, key: str, **kw: Any
) -> tuple[uuid.UUID, bool]:
    with UnitOfWork(factory, org.id) as uow:
        return queue.enqueue(
            uow.session,
            org_id=org.id,
            job_type=job_type,
            payload={"k": key},
            idempotency_key=key,
            **kw,
        )


def job_row(engine: Engine, job_id: uuid.UUID) -> Any:
    with engine.connect() as conn:
        return conn.execute(
            text(
                "SELECT status, attempts, run_after > now() AS delayed, last_error, result, "
                "locked_by FROM app.jobs WHERE id = :id"
            ),
            {"id": job_id},
        ).one()


def claim(factory: sessionmaker[Session], job_type: str, lease: int = 60) -> ClaimedJob | None:
    return queue.claim(factory, worker_id="w-test", job_types=[job_type], lease_seconds=lease)


def test_enqueue_is_idempotent(
    factory: sessionmaker[Session], make_org: OrgFactory, job_type: str
) -> None:
    org = make_org()
    first, created_first = enqueue(factory, org, job_type, "same-key")
    second, created_second = enqueue(factory, org, job_type, "same-key")
    assert first == second
    assert (created_first, created_second) == (True, False)


def test_enqueue_requeues_a_failed_job(
    factory: sessionmaker[Session], migrator_engine: Engine, make_org: OrgFactory, job_type: str
) -> None:
    org = make_org()
    job_id, _ = enqueue(factory, org, job_type, "k")
    with migrator_engine.begin() as conn:
        conn.execute(
            text("UPDATE app.jobs SET status='failed', attempts=3, last_error='x' WHERE id=:id"),
            {"id": job_id},
        )
    again, created = enqueue(factory, org, job_type, "k")
    assert (again, created) == (job_id, True)
    row = job_row(migrator_engine, job_id)
    assert (row.status, row.attempts, row.last_error) == ("queued", 0, None)


def test_claim_marks_running_and_counts_attempts(
    factory: sessionmaker[Session], migrator_engine: Engine, make_org: OrgFactory, job_type: str
) -> None:
    org = make_org()
    job_id, _ = enqueue(factory, org, job_type, "k")
    job = claim(factory, job_type)
    assert job is not None
    assert (job.id, job.org_id, job.attempts, job.payload) == (job_id, org.id, 1, {"k": "k"})
    row = job_row(migrator_engine, job_id)
    assert (row.status, row.locked_by) == ("running", "w-test")
    assert claim(factory, job_type) is None  # nothing else to do


def test_skip_locked_gives_concurrent_workers_different_jobs(
    factory: sessionmaker[Session], migrator_engine: Engine, make_org: OrgFactory, job_type: str
) -> None:
    org = make_org()
    first, _ = enqueue(factory, org, job_type, "a")
    second, _ = enqueue(factory, org, job_type, "b")
    # Another "worker" holds a row lock on the first job, mid-claim.
    with migrator_engine.connect() as other:
        other.execute(text("SELECT 1 FROM app.jobs WHERE id = :id FOR UPDATE"), {"id": first})
        job = claim(factory, job_type)  # must not block, must skip the locked row
        assert job is not None
        assert job.id == second
        other.rollback()


def test_future_jobs_are_not_claimed(
    factory: sessionmaker[Session], migrator_engine: Engine, make_org: OrgFactory, job_type: str
) -> None:
    org = make_org()
    job_id, _ = enqueue(factory, org, job_type, "k")
    with migrator_engine.begin() as conn:
        conn.execute(
            text("UPDATE app.jobs SET run_after = now() + interval '1 hour' WHERE id = :id"),
            {"id": job_id},
        )
    assert claim(factory, job_type) is None


def test_retryable_failure_backs_off_then_fails_permanently(
    factory: sessionmaker[Session], migrator_engine: Engine, make_org: OrgFactory, job_type: str
) -> None:
    org = make_org()
    job_id, _ = enqueue(factory, org, job_type, "k", max_attempts=2)

    job = claim(factory, job_type)
    assert job is not None
    with UnitOfWork(factory, org.id) as uow:
        status = queue.mark_failed(uow.session, job, "boom", retryable=True)
    row = job_row(migrator_engine, job_id)
    assert (status.value, row.status, row.delayed, row.last_error) == (
        "queued",
        "queued",
        True,
        "boom",
    )

    with migrator_engine.begin() as conn:  # skip the backoff wait
        conn.execute(text("UPDATE app.jobs SET run_after = now() WHERE id = :id"), {"id": job_id})
    job = claim(factory, job_type)
    assert job is not None
    assert job.attempts == 2
    with UnitOfWork(factory, org.id) as uow:
        status = queue.mark_failed(uow.session, job, "boom again", retryable=True)
    assert status.value == "failed"  # no attempts left
    assert job_row(migrator_engine, job_id).status == "failed"


def test_expired_lease_is_reclaimed_or_failed(
    factory: sessionmaker[Session], migrator_engine: Engine, make_org: OrgFactory, job_type: str
) -> None:
    org = make_org()
    job_id, _ = enqueue(factory, org, job_type, "k", max_attempts=2)
    assert claim(factory, job_type) is not None

    def expire() -> None:
        with migrator_engine.begin() as conn:
            conn.execute(
                text("UPDATE app.jobs SET locked_at = now() - interval '2 hours' WHERE id = :id"),
                {"id": job_id},
            )

    assert claim(factory, job_type) is None  # lease still valid: not reclaimed
    expire()
    reclaimed = claim(factory, job_type)  # the worker "died"; another takes over
    assert reclaimed is not None
    assert reclaimed.attempts == 2
    expire()
    assert claim(factory, job_type) is None
    row = job_row(migrator_engine, job_id)
    assert (row.status, row.last_error) == ("failed", "worker lease expired; no attempts left")


def test_worker_records_success_permanent_and_retryable_failures(
    factory: sessionmaker[Session], migrator_engine: Engine, make_org: OrgFactory, job_type: str
) -> None:
    org = make_org()
    ok, _ = enqueue(factory, org, job_type, "ok")
    bad_input, _ = enqueue(factory, org, job_type, "bad_input")
    flaky, _ = enqueue(factory, org, job_type, "flaky")

    def handler(job: ClaimedJob) -> dict[str, Any]:
        if job.payload["k"] == "bad_input":
            raise DataQualityError("The file has no rows.")
        if job.payload["k"] == "flaky":
            raise ConnectionError("database went away")
        return {"answer": 42}

    worker = Worker(factory, {job_type: handler}, worker_id="w-1")
    assert worker.run_until_empty() == 3

    assert job_row(migrator_engine, ok).result == {"answer": 42}
    assert job_row(migrator_engine, ok).status == "succeeded"
    permanent = job_row(migrator_engine, bad_input)
    assert (permanent.status, permanent.attempts, permanent.last_error) == (
        "failed",
        1,
        "The file has no rows.",
    )
    retry = job_row(migrator_engine, flaky)
    assert (retry.status, retry.delayed) == ("queued", True)
    assert "database went away" in retry.last_error


def test_worker_stop_ends_run_forever(factory: sessionmaker[Session], job_type: str) -> None:
    worker = Worker(factory, {job_type: lambda _job: {}}, poll_interval_seconds=0.01)
    worker.stop()
    worker.run_forever()  # returns immediately instead of polling
    assert worker.run_until_empty() == 0
