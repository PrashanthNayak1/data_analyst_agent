"""Queries, analytical tools and evidence (Phase 3c).

- ``POST /api/v1/queries`` - a ``QueryIntent`` -> rows + evidence id
- ``GET  /api/v1/tools`` - the tools and their parameter schemas
- ``POST /api/v1/tools/{name}`` - run a tool -> named outputs + evidence id
- ``GET  /api/v1/evidence`` - the caller's recent evidence
- ``GET  /api/v1/evidence/{id}`` - one record, with the SQL behind it
- ``GET  /api/v1/evidence/{id}/lineage`` - metric versions, dataset versions, sources
- ``POST /api/v1/ask`` - a question in plain language (Phase 4: one query, no conversation)

Every successful query or tool response carries an ``evidence_id``.
"""

from __future__ import annotations

import datetime as dt
import uuid
from decimal import Decimal
from typing import Annotated, Any

from fastapi import APIRouter, Body, Path, Query
from pydantic import BaseModel, Field

from insight_engine.analytics import evidence
from insight_engine.analytics.tools import TOOLS
from insight_engine.api.dependencies import (
    AnalysisServiceDep,
    RetrievalAgentDep,
    SecurityContextDep,
    SessionFactoryDep,
)
from insight_engine.persistence.models import EvidenceRecord
from insight_engine.semantic.intent import QueryIntent
from insight_engine.semantic.query import QueryResult, jsonable

router = APIRouter(prefix="/api/v1", tags=["analysis"])
ToolName = Annotated[str, Path(pattern=r"^[a-z_]{1,50}$")]


class ColumnOut(BaseModel):
    name: str
    role: str  # period | dimension | metric
    masked: bool


class QueryOut(BaseModel):
    evidence_id: uuid.UUID
    query_id: uuid.UUID
    columns: list[ColumnOut]
    rows: list[list[Any]]
    truncated: bool
    sql_hash: str
    dataset_version_ids: list[uuid.UUID]
    metric_version_ids: list[uuid.UUID]
    time_window: tuple[dt.date, dt.date] | None
    duration_ms: int


class ToolInfoOut(BaseModel):
    name: str
    description: str
    params_schema: dict[str, Any]


class ToolOut(BaseModel):
    tool: str
    evidence_id: uuid.UUID
    query_id: uuid.UUID
    output: dict[str, Any]


class EvidenceSummaryOut(BaseModel):
    id: uuid.UUID
    kind: str
    name: str
    result_hash: str
    created_at: dt.datetime


class EvidenceOut(EvidenceSummaryOut):
    user_id: uuid.UUID | None
    run_id: uuid.UUID | None
    inputs: dict[str, Any]
    method: dict[str, Any]
    outputs: dict[str, Any]
    dataset_version_ids: list[uuid.UUID]
    metric_version_ids: list[uuid.UUID]
    sql_text: str | None
    sql_params: dict[str, Any] | None


class NodeOut(BaseModel):
    type: str
    id: uuid.UUID
    label: str


class LinkOut(BaseModel):
    from_type: str
    from_id: uuid.UUID
    to_type: str
    to_id: uuid.UUID
    relation: str


class EvidenceLineageOut(BaseModel):
    nodes: list[NodeOut]
    edges: list[LinkOut]


def _rows(result: QueryResult) -> list[list[Any]]:
    rows: list[list[Any]] = jsonable([list(r) for r in result.rows])
    return rows


@router.post("/queries", response_model=QueryOut)
def run_query(
    intent: QueryIntent, context: SecurityContextDep, analysis: AnalysisServiceDep
) -> QueryOut:
    answer = analysis.query(context, intent)
    r = answer.result
    return QueryOut(
        evidence_id=answer.evidence.id,
        query_id=r.query_id,
        columns=[ColumnOut(name=c.name, role=c.role, masked=c.masked) for c in r.columns],
        rows=_rows(r),
        truncated=r.truncated,
        sql_hash=r.sql_hash,
        dataset_version_ids=list(r.dataset_version_ids),
        metric_version_ids=list(r.metric_version_ids),
        time_window=r.time_window,
        duration_ms=r.duration_ms,
    )


@router.get("/tools", response_model=list[ToolInfoOut])
def list_tools(_context: SecurityContextDep) -> list[ToolInfoOut]:
    return [
        ToolInfoOut(
            name=t.name, description=t.description, params_schema=t.params.model_json_schema()
        )
        for t in TOOLS.values()
    ]


@router.post("/tools/{name}", response_model=ToolOut)
def run_tool(
    name: ToolName,
    params: Annotated[dict[str, Any], Body()],
    context: SecurityContextDep,
    analysis: AnalysisServiceDep,
) -> ToolOut:
    answer = analysis.run_tool(context, name, params)
    return ToolOut(
        tool=answer.tool,
        evidence_id=answer.evidence.id,
        query_id=answer.result.query_id,
        output=answer.output,
    )


def _summary(row: EvidenceRecord) -> EvidenceSummaryOut:
    return EvidenceSummaryOut(
        id=row.id,
        kind=row.kind,
        name=row.name,
        result_hash=row.result_hash,
        created_at=row.created_at,
    )


@router.get("/evidence", response_model=list[EvidenceSummaryOut])
def list_evidence(
    context: SecurityContextDep,
    session_factory: SessionFactoryDep,
    limit: Annotated[int, Query(ge=1, le=200)] = 50,
) -> list[EvidenceSummaryOut]:
    return [_summary(r) for r in evidence.list_recent(session_factory, context, limit)]


@router.get("/evidence/{evidence_id}", response_model=EvidenceOut)
def get_evidence(
    evidence_id: uuid.UUID, context: SecurityContextDep, session_factory: SessionFactoryDep
) -> EvidenceOut:
    row, audit = evidence.get(session_factory, context, evidence_id)
    return EvidenceOut(
        **_summary(row).model_dump(),
        user_id=row.user_id,
        run_id=row.run_id,
        inputs=row.inputs,
        method=row.method,
        outputs=row.outputs,
        dataset_version_ids=row.dataset_version_ids,
        metric_version_ids=row.metric_version_ids,
        sql_text=audit.sql_text if audit else None,
        sql_params=audit.params if audit else None,
    )


@router.get("/evidence/{evidence_id}/lineage", response_model=EvidenceLineageOut)
def evidence_lineage(
    evidence_id: uuid.UUID, context: SecurityContextDep, session_factory: SessionFactoryDep
) -> EvidenceLineageOut:
    graph = evidence.lineage(session_factory, context, evidence_id)
    return EvidenceLineageOut(
        nodes=[NodeOut.model_validate(n, from_attributes=True) for n in graph.nodes],
        edges=[LinkOut.model_validate(e, from_attributes=True) for e in graph.edges],
    )


# ----------------------------------------------------------------------------- ask (Phase 4)


class AskIn(BaseModel):
    question: Annotated[str, Field(min_length=3, max_length=2000)]


class CaveatOut(BaseModel):
    dataset: str
    version_no: int
    severity: str
    message: str


class LLMSpendOut(BaseModel):
    model: str | None
    trace_id: uuid.UUID | None
    calls: int
    input_tokens: int
    output_tokens: int
    cost_usd: Decimal | None  # None when a model's price is unknown


class AskOut(BaseModel):
    status: str  # answered | needs_clarification | cannot_answer | failed
    question: str
    message: str | None
    intent: dict[str, Any] | None
    evidence_id: uuid.UUID | None
    query_id: uuid.UUID | None
    sql_hash: str | None
    columns: list[ColumnOut]
    rows: list[list[Any]]
    truncated: bool
    caveats: list[CaveatOut]
    data_certified: bool | None
    llm: LLMSpendOut


@router.post("/ask", response_model=AskOut)
def ask(body: AskIn, context: SecurityContextDep, retrieval: RetrievalAgentDep) -> AskOut:
    """A question in plain language -> one semantic query -> rows, evidence and caveats."""
    outcome = retrieval.answer(context, body.question)
    result = outcome.answer.result if outcome.answer else None
    spend = outcome.spend
    return AskOut(
        status=outcome.status,
        question=outcome.question,
        message=outcome.message,
        intent=outcome.intent.model_dump(mode="json", exclude_defaults=True)
        if outcome.intent
        else None,
        evidence_id=outcome.answer.evidence.id if outcome.answer else None,
        query_id=result.query_id if result else None,
        sql_hash=result.sql_hash if result else None,
        columns=[ColumnOut(name=c.name, role=c.role, masked=c.masked) for c in result.columns]
        if result
        else [],
        rows=_rows(result) if result else [],
        truncated=result.truncated if result else False,
        caveats=[
            CaveatOut.model_validate(c, from_attributes=True)
            for c in (outcome.quality.caveats if outcome.quality else [])
        ],
        data_certified=outcome.quality.all_certified if outcome.quality else None,
        llm=LLMSpendOut(
            model=outcome.model,
            trace_id=outcome.trace_id,
            calls=spend.calls,
            input_tokens=spend.input_tokens,
            output_tokens=spend.output_tokens,
            cost_usd=spend.cost_usd if spend.cost_known else None,
        ),
    )
