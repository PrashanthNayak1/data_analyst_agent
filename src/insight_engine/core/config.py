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
from typing import Annotated, Literal, Self

from pydantic import (
    AliasChoices,
    Field,
    SecretStr,
    ValidationError,
    field_validator,
    model_validator,
)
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

    # --- Database -----------------------------------------------------------
    # SecretStr: the URL contains a password, so it is masked in repr/logs.
    # database_url connects as the least-privileged application role (ie_app);
    # migration_database_url connects as the schema owner (ie_migrator) and is
    # used only by Alembic, never by the running application.
    database_url: SecretStr | None = None
    migration_database_url: SecretStr | None = None
    # Connects as ie_ingest: owns the per-organisation warehouse schemas.
    # Used only by the worker, never by the API process.
    ingest_database_url: SecretStr | None = None
    # Connects as ie_query (D-24): analytical queries only, each one switched to
    # the organisation's read-only reader role inside a read-only transaction.
    query_database_url: SecretStr | None = None
    db_pool_size: int = Field(default=5, ge=1, le=50)
    db_statement_timeout_ms: int = Field(default=30_000, ge=100, le=600_000)

    # --- Analytical queries (Phase 3b) -------------------------------------------
    query_statement_timeout_ms: int = Field(default=15_000, ge=100, le=600_000)
    query_max_rows: int = Field(default=10_000, ge=1, le=1_000_000)

    # --- LLM (Phase 4, D-07 and D-16: OpenAI) ----------------------------------
    # Read from IE_OPENAI_API_KEY or the SDK's usual OPENAI_API_KEY. Never logged.
    # The pydantic mypy plugin cannot check AliasChoices; the field still has a default.
    openai_api_key: SecretStr | None = Field(  # type: ignore[pydantic-alias]
        default=None, validation_alias=AliasChoices("IE_OPENAI_API_KEY", "OPENAI_API_KEY")
    )
    llm_model: str = Field(default="gpt-5-mini", min_length=1, max_length=100)
    # Reasoning models (gpt-5 family) only; set to "none" for models without it.
    llm_reasoning_effort: Literal["none", "minimal", "low", "medium", "high"] = "low"
    llm_timeout_seconds: float = Field(default=60.0, gt=0, le=600)
    llm_max_retries: int = Field(default=2, ge=0, le=5)  # transient errors only
    llm_max_output_tokens: int = Field(default=4_000, ge=100, le=100_000)

    # --- Uploads and ingestion (D-22) ---------------------------------------
    storage_dir: str = "data"
    max_upload_bytes: int = Field(default=100 * 1024 * 1024, ge=1024)
    max_upload_rows: int = Field(default=2_000_000, ge=1)
    max_upload_columns: int = Field(default=500, ge=1, le=1600)  # PostgreSQL max is 1600
    # A load fails if more than this share of data rows is malformed.
    max_malformed_row_ratio: float = Field(default=0.05, ge=0.0, le=1.0)

    # --- Worker -----------------------------------------------------------------
    worker_poll_interval_seconds: float = Field(default=1.0, gt=0, le=60)
    worker_lease_seconds: int = Field(default=900, ge=30)

    # --- Development identity (ADR / D-21) -----------------------------------
    # Until real login exists (Phase 11), local/test requests run as a seeded
    # development user. This is refused in staging and production.
    dev_identity_enabled: bool = False
    dev_org_slug: str = Field(default="dev-org", pattern=r"^[a-z0-9][a-z0-9-]{1,48}[a-z0-9]$")
    dev_user_email: str = "dev.user@example.test"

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

    @model_validator(mode="after")
    def _dev_identity_only_outside_deployed_environments(self) -> Self:
        if self.dev_identity_enabled and self.environment not in (
            Environment.LOCAL,
            Environment.TEST,
        ):
            raise ValueError(
                "dev_identity_enabled is only allowed when IE_ENVIRONMENT is local or test"
            )
        return self

    @property
    def is_production(self) -> bool:
        return self.environment is Environment.PRODUCTION


def _describe(loc: tuple[int | str, ...], msg: str) -> str:
    """Format one validation error, naming the environment variable when known."""
    if not loc:  # model-level rule spanning several settings
        return msg
    return f"IE_{'_'.join(str(part) for part in loc).upper()}: {msg}"


def load_settings(**overrides: object) -> Settings:
    """Build settings from the environment, converting validation errors into
    a single readable :class:`ConfigurationError`.

    ``overrides`` exist for tests; production code calls :func:`get_settings`.
    """
    try:
        return Settings(**overrides)  # type: ignore[arg-type]
    except ValidationError as exc:
        problems = "; ".join(_describe(err["loc"], err["msg"]) for err in exc.errors())
        raise ConfigurationError(f"Invalid configuration - {problems}") from exc


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    """Process-wide settings, loaded once and cached."""
    return load_settings()
