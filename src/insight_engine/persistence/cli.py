"""Database command-line tool: ``uv run insight-engine-db <command>``.

Commands:
  seed-dev   create the development organisation, user and admin membership

Schema migrations use Alembic directly: ``uv run alembic upgrade head``.
"""

from __future__ import annotations

import argparse
import sys

from insight_engine.core.config import Environment, get_settings
from insight_engine.core.errors import ConfigurationError
from insight_engine.persistence.database import create_db_engine
from insight_engine.persistence.seed import seed_dev_identity


def _seed_dev() -> int:
    settings = get_settings()
    if settings.environment not in (Environment.LOCAL, Environment.TEST):
        print("seed-dev is only allowed when IE_ENVIRONMENT is local or test.", file=sys.stderr)
        return 1
    if settings.migration_database_url is None:
        print("IE_MIGRATION_DATABASE_URL is not set.", file=sys.stderr)
        return 1
    engine = create_db_engine(
        settings.migration_database_url.get_secret_value(),
        statement_timeout_ms=settings.db_statement_timeout_ms,
        pool_size=1,
    )
    try:
        org_id, user_id = seed_dev_identity(
            engine,
            org_slug=settings.dev_org_slug,
            org_name="Development Organisation",
            user_email=settings.dev_user_email,
        )
    finally:
        engine.dispose()
    print(f"Seeded organisation {settings.dev_org_slug} ({org_id})")
    print(f"Seeded user {settings.dev_user_email} ({user_id}) as org_admin")
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="insight-engine-db", description=__doc__.splitlines()[0])
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("seed-dev", help="create the development organisation and user")
    args = parser.parse_args(argv)

    try:
        if args.command == "seed-dev":
            return _seed_dev()
    except ConfigurationError as exc:
        print(f"Aborted: {exc.public_message}", file=sys.stderr)
        return 1
    return 2  # pragma: no cover - argparse rejects unknown commands


if __name__ == "__main__":
    raise SystemExit(main())
