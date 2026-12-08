"""Command-line entry point: ``uv run insight-engine-api``.

Loads and validates configuration *before* starting the server. If the
configuration is invalid the process prints one clear message and exits with
status 1 - it never starts in a half-configured state.
"""

from __future__ import annotations

import sys

import uvicorn

from insight_engine.core.config import get_settings
from insight_engine.core.errors import ConfigurationError


def run() -> None:
    try:
        settings = get_settings()
    except ConfigurationError as exc:
        print(f"Startup aborted: {exc.public_message}", file=sys.stderr)
        raise SystemExit(1) from exc

    from insight_engine.api.app import create_app

    uvicorn.run(
        create_app(settings),
        host=settings.api_host,
        port=settings.api_port,
        log_config=None,  # logging is configured by create_app (structlog)
    )


if __name__ == "__main__":
    run()
