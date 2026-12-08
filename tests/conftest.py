"""Shared pytest fixtures.

Tests must be isolated from the developer's machine: we remove every ``IE_*``
environment variable and never read the local ``.env`` file, so a test passes
or fails the same way on any machine and in CI.
"""

from __future__ import annotations

import os
from collections.abc import Iterator

import hypothesis
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from insight_engine.api.app import create_app
from insight_engine.core.config import Settings, get_settings, load_settings

# Property tests (Phase 3c): the same examples on every run and machine, so a
# failure in CI reproduces locally; no per-example deadline, which flakes on slow runners.
hypothesis.settings.register_profile("insight_engine", derandomize=True, deadline=None)
hypothesis.settings.load_profile("insight_engine")


@pytest.fixture(autouse=True)
def _isolated_environment(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    for key in list(os.environ):
        if key.startswith("IE_") or key == "OPENAI_API_KEY":  # tests never use a real key
            monkeypatch.delenv(key, raising=False)
    get_settings.cache_clear()
    yield
    get_settings.cache_clear()


@pytest.fixture
def settings() -> Settings:
    return load_settings(_env_file=None, environment="test", log_format="json")


@pytest.fixture
def app(settings: Settings) -> FastAPI:
    return create_app(settings)


@pytest.fixture
def client(app: FastAPI) -> Iterator[TestClient]:
    # raise_server_exceptions=False: let our error handling produce the 500
    # response instead of re-raising inside the test.
    with TestClient(app, raise_server_exceptions=False) as test_client:
        yield test_client
