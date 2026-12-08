"""Worker process entry point: ``uv run insight-engine-worker``.

This module is the worker's *composition root*: the one place that reads
settings, builds engines and storage, and registers job handlers. The job
and ingestion modules themselves receive their dependencies as arguments,
which keeps them testable.

Options:
  --burst   process queued jobs until the queue is empty, then exit (tests, cron)
  (default) run until interrupted (Ctrl+C / SIGTERM)
"""

from __future__ import annotations

import argparse
import signal
import sys
from types import FrameType

from sqlalchemy import Engine

from insight_engine.core.config import Settings, get_settings
from insight_engine.core.errors import ConfigurationError
from insight_engine.core.logging import configure_logging
from insight_engine.ingestion.pipeline import INGEST_JOB_TYPE, IngestionPipeline, IngestLimits
from insight_engine.ingestion.storage import LocalFileStorage
from insight_engine.jobs.worker import Worker
from insight_engine.persistence.database import create_app_engine, create_session_factory
from insight_engine.quality.service import ASSESS_JOB_TYPE, QualityAssessor


def build_worker(settings: Settings) -> tuple[Worker, Engine]:
    """Build a worker from settings. Returns (worker, engine) so callers can dispose it."""
    if settings.ingest_database_url is None:
        raise ConfigurationError("IE_INGEST_DATABASE_URL is not configured.")
    ingest_url = settings.ingest_database_url.get_secret_value()
    engine = create_app_engine(settings)
    session_factory = create_session_factory(engine)
    pipeline = IngestionPipeline(
        session_factory,
        LocalFileStorage(settings.storage_dir),
        ingest_url,
        IngestLimits(
            max_rows=settings.max_upload_rows,
            max_columns=settings.max_upload_columns,
            max_malformed_ratio=settings.max_malformed_row_ratio,
        ),
    )
    worker = Worker(
        session_factory,
        {
            INGEST_JOB_TYPE: pipeline,
            ASSESS_JOB_TYPE: QualityAssessor(session_factory, ingest_url),
        },
        lease_seconds=settings.worker_lease_seconds,
        poll_interval_seconds=settings.worker_poll_interval_seconds,
    )
    return worker, engine


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="insight-engine-worker", description=__doc__.splitlines()[0]
    )
    parser.add_argument("--burst", action="store_true", help="exit when the queue is empty")
    args = parser.parse_args(argv)

    try:
        settings = get_settings()
        configure_logging(level=settings.log_level.value, fmt=settings.log_format.value)
        worker, engine = build_worker(settings)
    except ConfigurationError as exc:
        print(f"Aborted: {exc.public_message}", file=sys.stderr)
        return 1

    def _graceful(signum: int, _frame: FrameType | None) -> None:
        # Finish the current job, then exit. A job killed mid-way is not lost:
        # its lease expires and another worker picks it up.
        worker.stop()

    signal.signal(signal.SIGINT, _graceful)
    signal.signal(signal.SIGTERM, _graceful)
    try:
        if args.burst:
            processed = worker.run_until_empty()
            print(f"Processed {processed} job(s).")
        else:
            worker.run_forever()
    finally:
        engine.dispose()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
