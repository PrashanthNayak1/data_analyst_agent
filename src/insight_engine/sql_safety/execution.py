"""Run one analytical SELECT as an organisation's read-only role (D-24).

Defence in depth: the compiler only emits single parameterised SELECTs, but
this layer does not *rely* on that. The database itself enforces:

1. **Read-only transaction** (``BEGIN READ ONLY``): INSERT, UPDATE, DELETE,
   DDL and ``nextval`` fail with "cannot execute ... in a read-only transaction".
2. **The tenant's role only.** The connection logs in as ``ie_query``, which
   has *no* privileges of its own (NOINHERIT membership). ``SET LOCAL ROLE
   ie_reader_<org>`` switches to that organisation's reader, which can SELECT
   only its own warehouse schema. Another organisation's schema, and the
   ``app`` metadata schema, are "permission denied".
3. **Bounded.** ``statement_timeout`` per transaction; at most ``max_rows + 1``
   rows are fetched (the extra row tells us the result was truncated).
4. **Predictable name resolution.** ``search_path`` is pinned to
   ``pg_catalog`` and the time zone to UTC, so the same SQL means the same
   thing in every session.

``SET LOCAL`` settings end with the transaction, so a pooled connection could
never leak one organisation's role into the next query. (Phase 5's validator
will additionally refuse SQL containing ``SET`` / ``RESET ROLE`` for
free-form queries.)
"""

from __future__ import annotations

import time
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

import psycopg
from psycopg import sql

from insight_engine.core.errors import QueryFailedError
from insight_engine.core.logging import get_logger

log = get_logger(__name__)


@dataclass(frozen=True)
class ExecutionLimits:
    statement_timeout_ms: int
    max_rows: int


@dataclass(frozen=True)
class ExecutionResult:
    rows: list[tuple[Any, ...]]
    truncated: bool
    duration_ms: int


def execute_read_only(
    conninfo: str,
    reader_role: str,
    query: str,
    params: Mapping[str, Any],
    limits: ExecutionLimits,
) -> ExecutionResult:
    started = time.perf_counter()
    try:
        with psycopg.connect(
            conninfo, connect_timeout=5, application_name="insight_engine_query"
        ) as conn:
            conn.read_only = True  # every transaction on this connection is BEGIN READ ONLY
            with conn.transaction():
                conn.execute(sql.SQL("SET LOCAL ROLE {}").format(sql.Identifier(reader_role)))
                conn.execute(
                    "SELECT set_config('statement_timeout', %s, true), "
                    "set_config('search_path', 'pg_catalog', true), "
                    "set_config('TimeZone', 'UTC', true)",
                    (str(limits.statement_timeout_ms),),
                )
                # The text was assembled by the compiler from validated parts only;
                # every value travels separately as a bound parameter.
                cursor = conn.execute(query, dict(params))
                rows = cursor.fetchmany(limits.max_rows + 1)
    except psycopg.errors.QueryCanceled:
        raise QueryFailedError(
            f"The query took longer than {limits.statement_timeout_ms / 1000:g} s and was stopped. "
            "Narrow the time range or remove dimensions."
        ) from None
    except psycopg.Error as exc:
        log.warning("query_failed", sqlstate=exc.sqlstate, error=str(exc).splitlines()[0])
        raise QueryFailedError(detail=str(exc).splitlines()[0]) from None
    truncated = len(rows) > limits.max_rows
    return ExecutionResult(
        rows=rows[: limits.max_rows],
        truncated=truncated,
        duration_ms=round((time.perf_counter() - started) * 1000),
    )
