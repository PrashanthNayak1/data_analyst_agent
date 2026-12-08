"""Token prices, so every LLM call records what it cost.

Source: OpenAI's pricing page (https://developers.openai.com/api/docs/pricing),
Standard tier, read on 2026-12-08. USD per 1M tokens. Prices change: update
this table (and its date) when they do. A model missing from the table still
works, but its calls record no cost and log a warning.
"""

from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal

from insight_engine.llm.types import Usage

PRICES_CHECKED_ON = "2026-12-08"
MILLION = Decimal(1_000_000)


@dataclass(frozen=True)
class Price:
    input: Decimal
    cached_input: Decimal
    output: Decimal


PRICES: dict[str, Price] = {
    "gpt-5-mini": Price(Decimal("0.25"), Decimal("0.025"), Decimal("2.00")),
    "gpt-5-nano": Price(Decimal("0.05"), Decimal("0.005"), Decimal("0.40")),
    "gpt-5": Price(Decimal("1.25"), Decimal("0.125"), Decimal("10.00")),
    "gpt-4.1-mini": Price(Decimal("0.40"), Decimal("0.10"), Decimal("1.60")),
    "gpt-4o-mini": Price(Decimal("0.15"), Decimal("0.075"), Decimal("0.60")),
}


def price_for(model: str) -> Price | None:
    """Exact name first, then a dated snapshot of a known model (``gpt-5-mini-2025-08-07``)."""
    if model in PRICES:
        return PRICES[model]
    for name in sorted(PRICES, key=len, reverse=True):
        if model.startswith(f"{name}-") and model[len(name) + 1 : len(name) + 2].isdigit():
            return PRICES[name]
    return None


def cost_usd(model: str, usage: Usage) -> Decimal | None:
    price = price_for(model)
    if price is None:
        return None
    uncached = max(usage.input_tokens - usage.cached_input_tokens, 0)
    total = (
        uncached * price.input
        + usage.cached_input_tokens * price.cached_input
        + usage.output_tokens * price.output
    ) / MILLION
    return total.quantize(Decimal("0.000001"))
