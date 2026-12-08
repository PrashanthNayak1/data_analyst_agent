"""Configuration must be validated at startup and fail with clear messages."""

from __future__ import annotations

import pytest
from pydantic import ValidationError

from insight_engine.core.config import (
    Environment,
    LogFormat,
    LogLevel,
    get_settings,
    load_settings,
)
from insight_engine.core.errors import ConfigurationError


def test_defaults_are_safe_for_local_development() -> None:
    settings = load_settings(_env_file=None)

    assert settings.environment is Environment.LOCAL
    assert settings.log_level is LogLevel.INFO
    assert settings.log_format is LogFormat.JSON
    assert settings.api_host == "127.0.0.1"  # not exposed on all interfaces by default
    assert settings.api_port == 8000
    assert settings.cors_origins == []
    assert settings.is_production is False


def test_values_are_read_from_prefixed_environment_variables(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("IE_ENVIRONMENT", "production")
    monkeypatch.setenv("IE_LOG_LEVEL", "DEBUG")
    monkeypatch.setenv("IE_API_PORT", "9000")

    settings = load_settings(_env_file=None)

    assert settings.environment is Environment.PRODUCTION
    assert settings.is_production is True
    assert settings.log_level is LogLevel.DEBUG
    assert settings.api_port == 9000


def test_unprefixed_variables_are_ignored(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("API_PORT", "1234")
    assert load_settings(_env_file=None).api_port == 8000


def test_cors_origins_are_split_from_a_comma_separated_string(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("IE_CORS_ORIGINS", "http://localhost:5173, https://app.example.com ,")

    settings = load_settings(_env_file=None)

    assert settings.cors_origins == ["http://localhost:5173", "https://app.example.com"]


@pytest.mark.parametrize("origin", ["*", "localhost:5173", "ftp://example.com"])
def test_unsafe_or_malformed_cors_origins_are_rejected(
    monkeypatch: pytest.MonkeyPatch, origin: str
) -> None:
    monkeypatch.setenv("IE_CORS_ORIGINS", origin)

    with pytest.raises(ConfigurationError, match="IE_CORS_ORIGINS"):
        load_settings(_env_file=None)


@pytest.mark.parametrize(
    ("variable", "value"),
    [
        ("IE_API_PORT", "not-a-number"),
        ("IE_API_PORT", "70000"),
        ("IE_ENVIRONMENT", "prod"),
        ("IE_LOG_LEVEL", "VERBOSE"),
    ],
)
def test_invalid_values_raise_configuration_error_naming_the_variable(
    monkeypatch: pytest.MonkeyPatch, variable: str, value: str
) -> None:
    monkeypatch.setenv(variable, value)

    with pytest.raises(ConfigurationError) as caught:
        load_settings(_env_file=None)

    assert variable in caught.value.public_message
    assert isinstance(caught.value.__cause__, ValidationError)


def test_settings_are_immutable() -> None:
    settings = load_settings(_env_file=None)

    with pytest.raises(ValidationError):
        settings.api_port = 1  # type: ignore[misc]


def test_get_settings_is_cached_until_cleared(monkeypatch: pytest.MonkeyPatch) -> None:
    first = get_settings()
    monkeypatch.setenv("IE_API_PORT", "9100")

    assert get_settings() is first  # cached: env change not visible

    get_settings.cache_clear()
    assert get_settings().api_port == 9100


@pytest.mark.parametrize("environment", ["staging", "production"])
def test_dev_identity_is_refused_outside_local_and_test(
    monkeypatch: pytest.MonkeyPatch, environment: str
) -> None:
    monkeypatch.setenv("IE_ENVIRONMENT", environment)
    monkeypatch.setenv("IE_DEV_IDENTITY_ENABLED", "true")

    with pytest.raises(
        ConfigurationError, match="only allowed when IE_ENVIRONMENT is local or test"
    ):
        load_settings(_env_file=None)


def test_database_urls_are_masked_in_repr(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("IE_DATABASE_URL", "postgresql+psycopg://u:topsecret@127.0.0.1/db")

    settings = load_settings(_env_file=None)

    assert "topsecret" not in repr(settings)
    assert settings.database_url is not None
    assert "topsecret" in settings.database_url.get_secret_value()
