"""Analytical tools and the one door every result goes through (D-25).

A *tool* is: typed parameters -> one semantic query -> a pure function from
``analytics`` -> named outputs. Phase 4's agent will call tools by name with
parameters it chose; it never sees SQL and never computes numbers itself.

``AnalysisService`` is the only way to get a result, and it writes **exactly
one evidence record per returned result**:

- ``query``: a semantic query answered directly -> evidence of kind ``query``;
- ``run_tool``: the tool's query is audited in ``query_audit`` but writes no
  evidence of its own; the tool's record holds the query's SQL hash and
  audit id, so one result = one record.

Failures (invalid parameters, rejected or failed queries) return nothing and
so write no evidence; rejected and failed *queries* are in ``query_audit``.

Tools refuse truncated results: a share, ranking or Pareto analysis of only
the first N groups would be silently wrong.
"""

from __future__ import annotations

import dataclasses
import datetime as dt
from collections.abc import Callable
from dataclasses import dataclass
from typing import Annotated, Any, Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationError
from sqlalchemy.orm import Session, sessionmaker

from insight_engine.analytics import evidence as evidence_store
from insight_engine.analytics.descriptive import describe
from insight_engine.analytics.kpi import kpi, last_complete_period, period_of, shift, year_ago
from insight_engine.analytics.segments import compare, pareto, rank
from insight_engine.core.errors import NotFoundError, QueryRejectedError, ValidationFailedError
from insight_engine.domain.enums import EvidenceKind, TimeGrain
from insight_engine.iam.context import SecurityContext
from insight_engine.persistence.models import EvidenceRecord
from insight_engine.persistence.unit_of_work import UnitOfWork
from insight_engine.semantic.intent import PERIOD, Filter, Name, QueryIntent, Scalar, TimeRange
from insight_engine.semantic.query import QueryResult, QueryService
from insight_engine.semantic.service import fiscal_year_start_month

# ----------------------------------------------------------------------------- parameters


class _Params(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class _Scoped(_Params):
    filters: Annotated[list[Filter], Field(max_length=20)] = []
    time_range: TimeRange | None = None


class DescribeParams(_Scoped):
    metric: Name
    dimensions: Annotated[list[Name], Field(min_length=1, max_length=5)]


class KpiParams(_Params):
    metric: Name
    time_grain: TimeGrain = TimeGrain.MONTH
    # Any date inside the period wanted; default: the last complete period.
    period: dt.date | None = None
    filters: Annotated[list[Filter], Field(max_length=20)] = []


class CompareParams(_Scoped):
    metric: Name
    dimension: Name
    baseline: Scalar | None = None  # a segment value; default: compare with the average


class RankParams(_Scoped):
    metric: Name
    dimension: Name
    n: Annotated[int, Field(ge=1, le=1000)] = 10
    direction: Literal["top", "bottom"] = "top"


class ParetoParams(_Scoped):
    metric: Name
    dimension: Name
    threshold: Annotated[float, Field(gt=0, le=1)] = 0.8


# ----------------------------------------------------------------------------- tools


@dataclass(frozen=True)
class Clock:
    today: dt.date
    fiscal_start: int


@dataclass(frozen=True)
class Tool:
    name: str
    description: str
    params: type[_Params]
    function: str  # recorded as the evidence method
    intent: Callable[[Any, Clock], dict[str, Any]]
    compute: Callable[[Any, QueryResult, Clock], Any]


def _column(result: QueryResult, name: str) -> int:
    return [c.name for c in result.columns].index(name)


def _pairs(result: QueryResult, dimension: str, metric: str) -> list[tuple[Any, Any]]:
    d, m = _column(result, dimension), _column(result, metric)
    return [(row[d], row[m]) for row in result.rows]


def _scope(p: _Scoped) -> dict[str, Any]:
    return {
        "filters": [f.model_dump(mode="json") for f in p.filters],
        "time_range": p.time_range.model_dump(mode="json") if p.time_range else None,
    }


def _grouped(p: Any, _clock: Clock) -> dict[str, Any]:
    return {"metrics": [p.metric], "dimensions": [p.dimension]} | _scope(p)


def _describe_intent(p: DescribeParams, _clock: Clock) -> dict[str, Any]:
    return {"metrics": [p.metric], "dimensions": list(p.dimensions)} | _scope(p)


def _describe(p: DescribeParams, result: QueryResult, _clock: Clock) -> Any:
    m = _column(result, p.metric)
    return {"metric": p.metric, "groups": len(result.rows)} | dataclasses.asdict(
        describe(row[m] for row in result.rows)
    )


def _kpi_period(p: KpiParams, clock: Clock) -> dt.date:
    if p.period is not None:
        return period_of(p.period, p.time_grain, clock.fiscal_start)
    return last_complete_period(clock.today, p.time_grain, clock.fiscal_start)


def _kpi_intent(p: KpiParams, clock: Clock) -> dict[str, Any]:
    period = _kpi_period(p, clock)
    start = min(shift(period, p.time_grain, -1), year_ago(period, p.time_grain))
    return {
        "metrics": [p.metric],
        "time_grain": p.time_grain.value,
        "time_range": {
            "start": start.isoformat(),
            "end": shift(period, p.time_grain, 1).isoformat(),
        },
        "filters": [f.model_dump(mode="json") for f in p.filters],
    }


def _kpi(p: KpiParams, result: QueryResult, clock: Clock) -> Any:
    series = dict(_pairs(result, PERIOD, p.metric))
    return {"metric": p.metric} | dataclasses.asdict(
        kpi(series, _kpi_period(p, clock), p.time_grain)
    )


def _compare(p: CompareParams, result: QueryResult, _clock: Clock) -> Any:
    return {"metric": p.metric, "dimension": p.dimension} | dataclasses.asdict(
        compare(_pairs(result, p.dimension, p.metric), p.baseline)
    )


def _rank(p: RankParams, result: QueryResult, _clock: Clock) -> Any:
    return {"metric": p.metric, "dimension": p.dimension} | dataclasses.asdict(
        rank(_pairs(result, p.dimension, p.metric), p.n, p.direction)
    )


def _pareto(p: ParetoParams, result: QueryResult, _clock: Clock) -> Any:
    return {"metric": p.metric, "dimension": p.dimension} | dataclasses.asdict(
        pareto(_pairs(result, p.dimension, p.metric), p.threshold)
    )


TOOLS: dict[str, Tool] = {
    t.name: t
    for t in (
        Tool(
            "describe",
            "Count, missing, sum, mean, standard deviation, min, quartiles and max of a "
            "metric across groups.",
            DescribeParams,
            "insight_engine.analytics.descriptive.describe",
            _describe_intent,
            _describe,
        ),
        Tool(
            "kpi",
            "A metric for one period with period-over-period and year-over-year change.",
            KpiParams,
            "insight_engine.analytics.kpi.kpi",
            _kpi_intent,
            _kpi,
        ),
        Tool(
            "compare",
            "Each segment's value, share of the total and difference from a baseline segment "
            "(or the average).",
            CompareParams,
            "insight_engine.analytics.segments.compare",
            _grouped,
            _compare,
        ),
        Tool(
            "rank",
            "Top or bottom N segments by a metric, with ties sharing a rank.",
            RankParams,
            "insight_engine.analytics.segments.rank",
            _grouped,
            _rank,
        ),
        Tool(
            "pareto",
            "Which few segments make up a share (default 80 %) of the total.",
            ParetoParams,
            "insight_engine.analytics.segments.pareto",
            _grouped,
            _pareto,
        ),
    )
}


# ----------------------------------------------------------------------------- service


@dataclass(frozen=True)
class Answer:
    result: QueryResult
    evidence: EvidenceRecord


@dataclass(frozen=True)
class ToolAnswer:
    tool: str
    output: dict[str, Any]
    result: QueryResult  # the query the tool ran
    evidence: EvidenceRecord


def _invalid(exc: ValidationError) -> ValidationFailedError:
    problems = "; ".join(
        f"{'.'.join(str(p) for p in e['loc']) or 'params'}: {e['msg']}" for e in exc.errors()
    )
    return ValidationFailedError(f"Invalid parameters - {problems}")


def _query_method(result: QueryResult) -> dict[str, Any]:
    return {"type": "sql", "sql_hash": result.sql_hash, "query_audit_id": str(result.query_id)}


class AnalysisService:
    def __init__(self, session_factory: sessionmaker[Session], queries: QueryService) -> None:
        self._session_factory = session_factory
        self._queries = queries

    def query(
        self,
        context: SecurityContext,
        intent: QueryIntent | dict[str, Any],
        *,
        source: str = "api",
    ) -> Answer:
        result = self._queries.run(context, intent, source=source)
        raw = intent.model_dump(mode="json") if isinstance(intent, QueryIntent) else intent
        record = evidence_store.record(
            self._session_factory,
            context,
            evidence_store.NewEvidence(
                kind=EvidenceKind.QUERY,
                name="query",
                inputs={"intent": raw, "time_window": result.time_window},
                method=_query_method(result),
                outputs={
                    "columns": [c.name for c in result.columns],
                    "rows": result.rows,
                    "truncated": result.truncated,
                },
                dataset_version_ids=tuple(result.dataset_version_ids),
                metric_version_ids=tuple(result.metric_version_ids),
                query_audit_id=result.query_id,
                context={"source": source},
            ),
        )
        return Answer(result, record)

    def run_tool(
        self,
        context: SecurityContext,
        name: str,
        params: dict[str, Any],
        *,
        source: str = "api",
    ) -> ToolAnswer:
        tool = TOOLS.get(name)
        if tool is None:
            raise NotFoundError(f"Tool {name!r} not found.")
        try:
            parsed = tool.params.model_validate(params)
        except ValidationError as exc:
            raise _invalid(exc) from None
        with UnitOfWork(self._session_factory, context.org_id) as uow:
            clock = Clock(self._queries.today(), fiscal_year_start_month(uow.session, context))
        intent = tool.intent(parsed, clock)
        result = self._queries.run(context, intent, source=f"tool:{name}")
        if result.truncated:
            raise QueryRejectedError(
                f"The {name} tool needs every group, but the result has more than "
                f"{len(result.rows)} rows. Add filters or a shorter time range."
            )
        try:
            output = evidence_store.jsonable(tool.compute(parsed, result, clock))
        except ValueError as exc:
            raise ValidationFailedError(str(exc)) from None
        record = evidence_store.record(
            self._session_factory,
            context,
            evidence_store.NewEvidence(
                kind=EvidenceKind.TOOL,
                name=name,
                inputs={
                    "params": parsed.model_dump(mode="json"),
                    "intent": intent,
                    "time_window": result.time_window,
                    "today": clock.today,
                    "fiscal_year_start_month": clock.fiscal_start,
                },
                method={
                    "type": "function",
                    "function": tool.function,
                    "code_version": evidence_store.CODE_VERSION,
                    "query": _query_method(result),
                },
                outputs=output,
                dataset_version_ids=tuple(result.dataset_version_ids),
                metric_version_ids=tuple(result.metric_version_ids),
                query_audit_id=result.query_id,
                context={"source": source},
            ),
        )
        return ToolAnswer(name, output, result, record)
