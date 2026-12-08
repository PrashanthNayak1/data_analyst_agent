"""The seed command refuses to run outside development environments."""

from __future__ import annotations

from pathlib import Path

import pytest

from insight_engine.persistence.cli import main


def test_seed_dev_refused_in_production(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("IE_ENVIRONMENT", "production")

    assert main(["seed-dev"]) == 1
    assert "only allowed" in capsys.readouterr().err


def test_seed_dev_requires_migration_url(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    tmp_path: Path,
) -> None:
    monkeypatch.chdir(tmp_path)  # no .env file here, so no URL is configured
    monkeypatch.setenv("IE_ENVIRONMENT", "test")

    assert main(["seed-dev"]) == 1
    assert "IE_MIGRATION_DATABASE_URL" in capsys.readouterr().err
