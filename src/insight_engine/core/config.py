"""Application configuration loaded from environment variables.

Why: configuration must be explicit, typed and validated *once at startup* so a
misconfigured deployment fails immediately with a clear message instead of
failing later in the middle of a user request (12-factor app, NFR config rules).

Every variable uses the ``IE_`` prefix, e.g. ``IE_LOG_LEVEL=DEBUG``.
A local ``.env`` file is read for development convenience only.
"""

from __future__ import annotations

from enum import StrEnum
from functools import lru_cache
from typing import Annotated

from pydantic import Field, ValidationError, field_validator
from pydantic_settings import BaseSettings, NoDecode, SettingsConfigDict

from insight_engine.core.errors import ConfigurationError


class Environment(StrEnum):
    LOCAL = "local"
    TEST = "test"
    STAGING = "staging"
    PRODUCTION = "production"


class LogLevel(StrEnum):
    DEBUG = "DEBUG"
    INFO = "INFO"
    WARNING = "WARNING"
    ERROR = "ERROR"


class LogFormat(StrEnum):
    JSON = "json"
    CONSOLE = "console"


class Settings(BaseSettings):
    """All runtime settings. Instances are immutable (``frozen=True``)."""

    model_config = SettingsConfigDict(
        env_prefix="IE_",
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
        frozen=True,
    )

    environment: Environment = Environment.LOCAL
    log_level: LogLevel = LogLevel.INFO
    log_format: LogFormat = LogFormat.JSON

    api_host: str = "127.0.0.1"
    api_port: int = Field(default=8000, ge=1, le=65535)

    # NoDecode: read the raw string and split it ourselves, instead of
    # pydantic-settings' default behaviour of expecting JSON for list fields.
    cors_origins: Annotated[list[str], NoDecode] = Field(default_factory=list)

    @field_validator("cors_origins", mode="before")
    @classmethod
    def _split_origins(cls, value: object) -> object:
        if isinstance(value, str):
            return [item.strip() for item in value.split(",") if item.strip()]
        return value

    @field_validator("cors_origins")
    @classmethod
    def _validate_origins(cls, origins: list[str]) -> list[str]:
        for origin in origins:
            if origin == "*":
                raise ValueError("wildcard '*' CORS origin is not allowed; list origins explicitly")
            if not origin.startswith(("http://", "https://")):
                raise ValueError(f"CORS origin must start with http:// or https://: {origin!r}")
        return origins

    @property
    def is_production(self) -> bool:
        return self.environment is Environment.PRODUCTION


def load_settings(**overrides: object) -> Settings:
    """Build settings from the environment, converting validation errors into
    a single readable :class:`ConfigurationError`.

    ``overrides`` exist for tests; production code calls :func:`get_settings`.
    """
    try:
        return Settings(**overrides)  # type: ignore[arg-type]
    except ValidationError as exc:
        problems = "; ".join(
            f"IE_{'_'.join(str(p) for p in err['loc']).upper()}: {err['msg']}"
            for err in exc.errors()
        )
        raise ConfigurationError(f"Invalid configuration - {problems}") from exc


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    """Process-wide settings, loaded once and cached."""
    return load_settings()
