"""The server refuses to start with invalid configuration."""

from __future__ import annotations

import pytest
import uvicorn

from insight_engine.api import server


def test_run_exits_with_status_1_and_clear_message_on_invalid_config(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("IE_API_PORT", "not-a-number")
    started: list[object] = []
    monkeypatch.setattr(uvicorn, "run", lambda *a, **k: started.append(a))

    with pytest.raises(SystemExit) as caught:
        server.run()

    assert caught.value.code == 1
    assert "IE_API_PORT" in capsys.readouterr().err
    assert started == []  # the server never started


def test_run_starts_uvicorn_with_configured_host_and_port(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("IE_API_PORT", "8123")
    monkeypatch.setenv("IE_API_HOST", "0.0.0.0")  # noqa: S104 - value under test only
    calls: list[dict[str, object]] = []
    monkeypatch.setattr(uvicorn, "run", lambda app, **kwargs: calls.append(kwargs))

    server.run()

    assert calls == [{"host": "0.0.0.0", "port": 8123, "log_config": None}]  # noqa: S104
