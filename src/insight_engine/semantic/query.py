"""Run a ``QueryIntent`` end to end: snapshot -> compile -> execute -> mask -> audit.

Every attempt is written to ``query_audit`` - succeeded, rejected (refused
before reaching the database) or failed (the database could not finish) - in
its own transaction, so even a refused query leaves a record of who asked for
what (D-25). Phase 3c adds an evidence record per query on top of this.
"""

from __future__ import annotations

import datetime as dt
import json
import uuid
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from pydantic import ValidationError
from sqlalchemy.orm import Session, sessionmaker

from insight_engine.catalog import pii
from insight_engine.catalog.access import STEWARD_ROLES
from insight_engine.core.errors import (
    InsightError,
    QueryFailedError,
    QueryRejectedError,
    ValidationFailedError,
)
from insight_engine.core.ids import uuid7
from insight_engine.domain.enums import QueryStatus
from insight_engine.iam.context import SecurityContext
from insight_engine.ingestion.naming import reader_role_for
from insight_engine.persistence.database import libpq_url
from insight_engine.persistence.models import QueryAudit
from insight_engine.persistence.unit_of_work import UnitOfWork
from insight_engine.semantic.compiler import CompiledQuery, OutputColumn, compile_intent
from insight_engine.semantic.intent import QueryIntent
from insight_engine.semantic.service import load_model
from insight_engine.sql_safety.execution import ExecutionLimits, execute_read_only


def _utc_today() -> dt.date:
    return dt.datetime.now(dt.UTC).date()


@dataclass(frozen=True)
class QueryResult:
    query_id: uuid.UUID  # the query_audit row
    columns: tuple[OutputColumn, ...]
    rows: list[tuple[Any, ...]]
    truncated: bool
    sql_hash: str
    dataset_version_ids: tuple[Any, ...]
    metric_version_ids: tuple[Any, ...]
    time_window: tuple[dt.date, dt.date] | None
    duration_ms: int


def jsonable(value: Any) -> Any:
    """Parameters and intents as JSON for the audit log (dates as ISO strings)."""
    return json.loads(json.dumps(value, default=str))


class QueryService:
    def __init__(
        self,
        session_factory: sessionmaker[Session],
        query_database_url: str,
        limits: ExecutionLimits,
        *,
        today: Callable[[], dt.date] = _utc_today,
    ) -> None:
        self._session_factory = session_factory
        self._conninfo = libpq_url(query_database_url)
        self._limits = limits
        self._today = today

    def today(self) -> dt.date:
        """The date relative time ranges are resolved against (injected in tests)."""
        return self._today()

    def run(
        self,
        context: SecurityContext,
        intent: QueryIntent | dict[str, Any],
        *,
        source: str = "api",
        run_id: uuid.UUID | None = None,
    ) -> QueryResult:
        raw = intent.model_dump(mode="json") if isinstance(intent, QueryIntent) else intent
        audit = _Audit(self._session_factory, context, raw, source, run_id)
        try:
            parsed = (
                intent if isinstance(intent, QueryIntent) else QueryIntent.model_validate(intent)
            )
        except ValidationError as exc:
            problems = "; ".join(
                f"{'.'.join(str(p) for p in e['loc']) or 'intent'}: {e['msg']}"
                for e in exc.errors()
            )
            error = ValidationFailedError(f"Invalid query - {problems}")
            audit.write(QueryStatus.REJECTED, error=error.public_message)
            raise error from None

        try:
            with UnitOfWork(self._session_factory, context.org_id) as uow:
                model = load_model(uow.session, context)
            compiled = compile_intent(
                model,
                parsed,
                today=self._today(),
                max_rows=self._limits.max_rows,
                # Entities in the snapshot are all readable; raw PII is for stewards.
                can_see_pii=context.role in STEWARD_ROLES,
            )
        except InsightError as exc:
            audit.write(QueryStatus.REJECTED, error=exc.public_message)
            raise

        try:
            executed = execute_read_only(
                self._conninfo,
                reader_role_for(model.schema),
                compiled.sql,
                compiled.params,
                ExecutionLimits(self._limits.statement_timeout_ms, compiled.limit),
            )
        except QueryFailedError as exc:
            audit.write(
                QueryStatus.FAILED, compiled=compiled, error=exc.detail or exc.public_message
            )
            raise

        rows = _mask(compiled, executed.rows)
        query_id = audit.write(
            QueryStatus.SUCCEEDED,
            compiled=compiled,
            row_count=len(rows),
            truncated=executed.truncated,
            duration_ms=executed.duration_ms,
        )
        return QueryResult(
            query_id=query_id,
            columns=compiled.columns,
            rows=rows,
            truncated=executed.truncated,
            sql_hash=compiled.sql_hash,
            dataset_version_ids=compiled.dataset_version_ids,
            metric_version_ids=compiled.metric_version_ids,
            time_window=compiled.time_window,
            duration_ms=executed.duration_ms,
        )


def _mask(compiled: CompiledQuery, rows: list[tuple[Any, ...]]) -> list[tuple[Any, ...]]:
    hidden = [i for i, c in enumerate(compiled.columns) if c.masked]
    if not hidden:
        return rows
    return [
        tuple(pii.mask_value(v) if i in hidden else v for i, v in enumerate(row)) for row in rows
    ]


class _Audit:
    def __init__(
        self,
        session_factory: sessionmaker[Session],
        context: SecurityContext,
        intent: dict[str, Any],
        source: str,
        run_id: uuid.UUID | None,
    ) -> None:
        self._factory = session_factory
        self._context = context
        self._intent = jsonable(intent)
        self._source = source
        self._run_id = run_id

    def write(
        self,
        status: QueryStatus,
        *,
        compiled: CompiledQuery | None = None,
        row_count: int | None = None,
        truncated: bool = False,
        duration_ms: int | None = None,
        error: str | None = None,
    ) -> uuid.UUID:
        record_id = uuid7()
        with UnitOfWork(self._factory, self._context.org_id) as uow:
            uow.session.add(
                QueryAudit(
                    id=record_id,
                    org_id=self._context.org_id,
                    user_id=self._context.user_id,
                    status=status.value,
                    intent=self._intent,
                    sql_text=compiled.sql if compiled else None,
                    sql_hash=compiled.sql_hash if compiled else None,
                    params=jsonable(compiled.params) if compiled else None,
                    dataset_version_ids=list(compiled.dataset_version_ids) if compiled else [],
                    metric_version_ids=list(compiled.metric_version_ids) if compiled else [],
                    row_count=row_count,
                    truncated=truncated,
                    duration_ms=duration_ms,
                    error=error[:2000] if error else None,
                    run_id=self._run_id,
                    context={"source": self._source},
                )
            )
        return record_id


__all__ = ["QueryRejectedError", "QueryResult", "QueryService"]
