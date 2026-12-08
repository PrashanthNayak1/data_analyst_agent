"""Alembic environment: how migrations connect and what they compare against.

The URL comes from (in order):
1. ``config.attributes["database_url"]`` - set programmatically by tests;
2. ``IE_MIGRATION_DATABASE_URL`` via application settings.

Migrations always run as the schema owner (``ie_migrator``), never as the
application role.
"""

from __future__ import annotations

from logging.config import fileConfig
from typing import Any

from alembic import context
from sqlalchemy import create_engine, pool

from insight_engine.core.config import get_settings
from insight_engine.persistence import models  # noqa: F401  (registers tables on Base.metadata)
from insight_engine.persistence.base import APP_SCHEMA, Base

config = context.config
if config.config_file_name is not None and not config.attributes.get("skip_logging_config"):
    fileConfig(config.config_file_name, disable_existing_loggers=False)
target_metadata = Base.metadata


def _database_url() -> str:
    explicit = config.attributes.get("database_url")
    if explicit:
        return str(explicit)
    url = get_settings().migration_database_url
    if url is None:
        raise RuntimeError("IE_MIGRATION_DATABASE_URL is not set (see .env.example).")
    return url.get_secret_value()


def _include_object(
    obj: Any, name: str | None, type_: str, reflected: bool, compare_to: Any
) -> bool:
    """Only manage objects in the app schema; warehouse schemas are dynamic."""
    if type_ == "table":
        return bool(obj.schema == APP_SCHEMA)
    return True


def _include_name(name: str | None, type_: str, parent_names: Any) -> bool:
    if type_ == "schema":
        return name == APP_SCHEMA
    return True


def run_migrations_offline() -> None:
    """Emit SQL to stdout instead of executing it (``alembic upgrade head --sql``)."""
    context.configure(
        url=_database_url(),
        target_metadata=target_metadata,
        literal_binds=True,
        include_schemas=True,
        include_object=_include_object,
        include_name=_include_name,
    )
    with context.begin_transaction():
        context.run_migrations()


def run_migrations_online() -> None:
    engine = create_engine(_database_url(), poolclass=pool.NullPool)
    with engine.connect() as connection:
        context.configure(
            connection=connection,
            target_metadata=target_metadata,
            include_schemas=True,
            include_object=_include_object,
            include_name=_include_name,
            compare_type=True,
            # Each migration runs in one transaction: PostgreSQL supports
            # transactional DDL, so a failed migration leaves no half-applied state.
            transaction_per_migration=True,
        )
        with context.begin_transaction():
            context.run_migrations()
    engine.dispose()


if context.is_offline_mode():
    run_migrations_offline()
else:
    run_migrations_online()
