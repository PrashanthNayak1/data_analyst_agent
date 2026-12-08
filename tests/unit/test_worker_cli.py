"""The worker entry point refuses to start without its configuration."""

from __future__ import annotations

from pathlib import Path

import pytest

from insight_engine.core.config import load_settings
from insight_engine.core.errors import ConfigurationError
from insight_engine.worker_cli import build_worker, main


def test_main_aborts_without_ingest_database(
    capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.chdir(tmp_path)  # no .env file here: settings come from the (empty) env only
    assert main(["--burst"]) == 1
    assert "IE_INGEST_DATABASE_URL" in capsys.readouterr().err


def test_build_worker_requires_app_database() -> None:
    settings = load_settings(
        _env_file=None, ingest_database_url="postgresql+psycopg://u:p@127.0.0.1:1/x"
    )
    with pytest.raises(ConfigurationError, match="IE_DATABASE_URL"):
        build_worker(settings)


def test_build_worker_registers_ingestion_handler() -> None:
    settings = load_settings(
        _env_file=None,
        database_url="postgresql+psycopg://u:p@127.0.0.1:1/x",
        ingest_database_url="postgresql+psycopg://u:p@127.0.0.1:1/x",
    )
    worker, engine = build_worker(settings)  # nothing connects until a job is claimed
    try:
        assert worker.worker_id
    finally:
        engine.dispose()
