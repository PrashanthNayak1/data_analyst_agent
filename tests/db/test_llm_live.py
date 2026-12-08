"""One real OpenAI call, end to end. Costs a fraction of a cent, so it is opt-in.

Run it with a key in .env (IE_OPENAI_API_KEY or OPENAI_API_KEY) and::

    IE_RUN_LIVE_LLM=1 uv run pytest tests/db/test_llm_live.py
"""

from __future__ import annotations

import os

import pytest

from insight_engine.agents.quality import QualityNode
from insight_engine.agents.registry import default_registry
from insight_engine.agents.retrieval import RetrievalAgent
from insight_engine.analytics.tools import AnalysisService
from insight_engine.core.config import load_settings
from insight_engine.llm.client import LLMClient, LLMSettings
from insight_engine.llm.openai_provider import OpenAIProvider
from tests.db.semantic_world import TODAY, World

# Read at import time: the root conftest clears these variables for each test.
_SETTINGS = load_settings()
_KEY = _SETTINGS.openai_api_key
_ENABLED = os.environ.get("IE_RUN_LIVE_LLM") == "1"

pytestmark = pytest.mark.skipif(
    not (_ENABLED and _KEY), reason="live LLM test: set IE_RUN_LIVE_LLM=1 and an OpenAI key"
)


def test_a_real_model_turns_a_question_into_a_query(world: World) -> None:
    assert _KEY is not None
    llm = LLMClient(
        OpenAIProvider(_KEY.get_secret_value(), reasoning_effort=_SETTINGS.llm_reasoning_effort),
        world.factory,
        LLMSettings(model=_SETTINGS.llm_model, max_output_tokens=_SETTINGS.llm_max_output_tokens),
    )
    agent = RetrievalAgent(
        world.factory,
        llm,
        default_registry(world.factory, AnalysisService(world.factory, world.service)),
        QualityNode(world.factory),
        today=lambda: TODAY,
    )
    outcome = agent.answer(world.steward, "What is the total revenue for each order status?")
    assert outcome.status == "answered", outcome.message
    assert outcome.intent is not None
    assert outcome.intent.metrics == ["revenue"]
    assert outcome.intent.dimensions == ["status"]
    assert outcome.answer is not None
    assert len(outcome.answer.result.rows) == 3
    assert outcome.spend.calls >= 1
    assert outcome.spend.cost_known
