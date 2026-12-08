"""Logs must be structured JSON, carry context, and never contain secrets."""

from __future__ import annotations

import json

import pytest
import structlog

from insight_engine.core.logging import (
    REDACTED,
    configure_logging,
    get_logger,
    redact_sensitive,
)


def _last_json_line(output: str) -> dict[str, object]:
    lines = [line for line in output.splitlines() if line.strip()]
    parsed: dict[str, object] = json.loads(lines[-1])
    return parsed


def test_sensitive_keys_are_redacted_at_any_depth() -> None:
    event = {
        "event": "connect",
        "password": "hunter2",
        "Authorization": "Bearer abc",
        "source": {"host": "db", "db_password": "s3cret", "nested": [{"api_key": "k"}]},
        "rows": 10,
    }

    result = redact_sensitive(None, "info", event)

    assert result["password"] == REDACTED
    assert result["Authorization"] == REDACTED
    assert result["source"]["db_password"] == REDACTED
    assert result["source"]["nested"][0]["api_key"] == REDACTED
    assert result["source"]["host"] == "db"
    assert result["rows"] == 10


def test_json_logs_include_level_timestamp_context_and_redaction(
    capsys: pytest.CaptureFixture[str],
) -> None:
    configure_logging(level="INFO", fmt="json")
    structlog.contextvars.bind_contextvars(request_id="req-12345678")
    try:
        get_logger("test").info("dataset_loaded", rows=3, token="should-not-appear")
    finally:
        structlog.contextvars.clear_contextvars()

    output = capsys.readouterr().out
    record = _last_json_line(output)

    assert record["event"] == "dataset_loaded"
    assert record["level"] == "info"
    assert record["request_id"] == "req-12345678"
    assert record["rows"] == 3
    assert record["token"] == REDACTED
    assert "should-not-appear" not in output
    assert str(record["timestamp"]).endswith("Z")  # UTC


def test_messages_below_configured_level_are_dropped(
    capsys: pytest.CaptureFixture[str],
) -> None:
    configure_logging(level="WARNING", fmt="json")

    get_logger("test").info("too_detailed")
    get_logger("test").warning("important")

    output = capsys.readouterr().out
    assert "too_detailed" not in output
    assert "important" in output
