"""The worker loop: claim a job, run its handler, record the outcome.

Error policy:
* ``InsightError`` (except ``ProviderError``) means the *input* is wrong - a
  malformed file, too many rows. Retrying cannot help: the job fails at once
  with the user-facing message.
* Anything else (lost DB connection, provider outage, bug) may be transient:
  retried with exponential backoff until ``max_attempts``.

The handler runs outside any database transaction of the worker itself; it
opens its own units of work, so a long load does not hold locks on the job row.
"""

from __future__ import annotations

import os
import socket
import threading
import uuid
from collections.abc import Callable
from typing import Any

import structlog
from sqlalchemy.orm import Session, sessionmaker

from insight_engine.core.errors import InsightError, ProviderError
from insight_engine.core.logging import get_logger
from insight_engine.jobs import queue
from insight_engine.jobs.queue import ClaimedJob
from insight_engine.persistence.unit_of_work import UnitOfWork

Handler = Callable[[ClaimedJob], dict[str, Any]]

log = get_logger(__name__)


def is_retryable(exc: BaseException) -> bool:
    return not isinstance(exc, InsightError) or isinstance(exc, ProviderError)


def default_worker_id() -> str:
    return f"{socket.gethostname()}:{os.getpid()}:{uuid.uuid4().hex[:6]}"


class Worker:
    def __init__(
        self,
        session_factory: sessionmaker[Session],
        handlers: dict[str, Handler],
        *,
        worker_id: str | None = None,
        lease_seconds: int = 900,
        poll_interval_seconds: float = 1.0,
    ) -> None:
        self._session_factory = session_factory
        self._handlers = handlers
        self.worker_id = worker_id or default_worker_id()
        self._lease_seconds = lease_seconds
        self._poll_interval = poll_interval_seconds
        self._stop = threading.Event()

    def stop(self) -> None:
        self._stop.set()

    def run_once(self) -> bool:
        """Process at most one job. Returns True if a job was processed."""
        job = queue.claim(
            self._session_factory,
            worker_id=self.worker_id,
            job_types=list(self._handlers),
            lease_seconds=self._lease_seconds,
        )
        if job is None:
            return False

        structlog.contextvars.bind_contextvars(
            job_id=str(job.id), org_id=str(job.org_id), job_type=job.type
        )
        try:
            log.info("job_started", attempt=job.attempts)
            try:
                result = self._handlers[job.type](job)
            except Exception as exc:
                retryable = is_retryable(exc)
                message = exc.public_message if isinstance(exc, InsightError) else repr(exc)
                with UnitOfWork(self._session_factory, job.org_id) as uow:
                    status = queue.mark_failed(uow.session, job, message, retryable=retryable)
                log.warning(
                    "job_failed",
                    next_status=status.value,
                    retryable=retryable,
                    error=message,
                    exc_info=retryable,  # tracebacks for unexpected errors only
                )
                return True
            with UnitOfWork(self._session_factory, job.org_id) as uow:
                queue.mark_succeeded(uow.session, job.id, result)
            log.info("job_succeeded")
            return True
        finally:
            structlog.contextvars.unbind_contextvars("job_id", "org_id", "job_type")

    def run_until_empty(self) -> int:
        processed = 0
        while not self._stop.is_set() and self.run_once():
            processed += 1
        return processed

    def run_forever(self) -> None:
        log.info("worker_started", worker_id=self.worker_id, job_types=list(self._handlers))
        while not self._stop.is_set():
            if not self.run_once():
                self._stop.wait(self._poll_interval)
        log.info("worker_stopped", worker_id=self.worker_id)
