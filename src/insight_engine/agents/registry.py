"""Tool registry with per-agent allowlists (agent architecture §5).

- A tool is a typed function: pydantic parameters in, a result out.
- Each agent may call only the tools on its allowlist. Any other call is
  refused, logged and written to ``audit_events`` as a security event.
- The caller's ``SecurityContext`` is passed by the platform, never taken
  from the LLM's arguments; parameter models forbid extra fields.
- No tool sends data out, writes data or runs code: an injected instruction
  has nothing dangerous to call (agent architecture §7).
"""

from __future__ import annotations

from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass
from enum import StrEnum
from typing import Any

from pydantic import BaseModel, ValidationError
from sqlalchemy.orm import Session, sessionmaker

from insight_engine.analytics.tools import TOOLS, AnalysisService
from insight_engine.core.errors import PermissionDeniedError, ValidationFailedError
from insight_engine.core.ids import uuid7
from insight_engine.core.logging import get_logger
from insight_engine.iam.context import SecurityContext
from insight_engine.persistence.models import AuditEvent
from insight_engine.persistence.unit_of_work import UnitOfWork
from insight_engine.semantic.intent import QueryIntent

log = get_logger(__name__)


class SideEffect(StrEnum):
    READ = "read"
    COMPUTE = "compute"
    WRITE = "write"
    EXTERNAL = "external"


@dataclass(frozen=True)
class AgentTool:
    name: str
    description: str
    params: type[BaseModel]
    side_effect: SideEffect
    handler: Callable[[SecurityContext, BaseModel], Any]


class ToolRegistry:
    def __init__(
        self,
        session_factory: sessionmaker[Session],
        tools: Iterable[AgentTool],
        allowlists: Mapping[str, frozenset[str]],
    ) -> None:
        self._session_factory = session_factory
        self._tools = {t.name: t for t in tools}
        unknown = {n for names in allowlists.values() for n in names} - set(self._tools)
        if unknown:
            raise ValueError(f"Allowlists name unknown tools: {sorted(unknown)}")
        self._allowlists = dict(allowlists)

    def allowed(self, agent: str) -> list[AgentTool]:
        return [self._tools[n] for n in sorted(self._allowlists.get(agent, frozenset()))]

    def call(
        self, context: SecurityContext, agent: str, name: str, params: Mapping[str, Any]
    ) -> Any:
        if name not in self._allowlists.get(agent, frozenset()):
            self._deny(context, agent, name)
            raise PermissionDeniedError(f"Agent {agent!r} may not use tool {name!r}.")
        tool = self._tools[name]
        try:
            parsed = tool.params.model_validate(dict(params))
        except ValidationError as exc:
            problems = "; ".join(
                f"{'.'.join(str(p) for p in e['loc']) or 'params'}: {e['msg']}"
                for e in exc.errors()
            )
            raise ValidationFailedError(f"Invalid parameters for {name} - {problems}") from None
        return tool.handler(context, parsed)

    def _deny(self, context: SecurityContext, agent: str, name: str) -> None:
        log.warning("tool_call_denied", agent=agent, tool=name, user_id=str(context.user_id))
        with UnitOfWork(self._session_factory, context.org_id) as uow:
            uow.session.add(
                AuditEvent(
                    id=uuid7(),
                    org_id=context.org_id,
                    actor_user_id=context.user_id,
                    action="security.tool_call_denied",
                    target_type="agent_tool",
                    target_id=name[:200],
                    details={"agent": agent, "tool": name[:200]},
                )
            )


# ----------------------------------------------------------------------------- default tools

RETRIEVAL = "retrieval"
ANALYST = "analyst"
ALLOWLISTS: dict[str, frozenset[str]] = {
    RETRIEVAL: frozenset({"run_query"}),
    ANALYST: frozenset(TOOLS),  # describe, kpi, compare, rank, pareto (Phase 6 uses these)
}


def default_registry(
    session_factory: sessionmaker[Session], analysis: AnalysisService
) -> ToolRegistry:
    def run_query(context: SecurityContext, params: BaseModel) -> Any:
        return analysis.query(context, params, source="agent:retrieval")  # type: ignore[arg-type]

    def tool_handler(name: str) -> Callable[[SecurityContext, BaseModel], Any]:
        def handler(context: SecurityContext, params: BaseModel) -> Any:
            return analysis.run_tool(
                context, name, params.model_dump(mode="json"), source="agent:analyst"
            )

        return handler

    tools = [
        AgentTool(
            "run_query",
            "Run a semantic query (metrics, dimensions, filters, time) and return rows "
            "with evidence.",
            QueryIntent,
            SideEffect.READ,
            run_query,
        ),
        *(
            AgentTool(t.name, t.description, t.params, SideEffect.COMPUTE, tool_handler(t.name))
            for t in TOOLS.values()
        ),
    ]
    return ToolRegistry(session_factory, tools, ALLOWLISTS)
