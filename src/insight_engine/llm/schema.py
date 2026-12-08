"""JSON schemas for structured outputs in OpenAI's *strict* mode.

Strict mode guarantees the answer parses against the schema, but only for a
subset of JSON Schema: every object must list **all** its properties as
required and forbid additional ones, and defaults are not allowed. Optional
fields are therefore expressed as "required but nullable".

Models used as LLM outputs are kept simple on purpose (no length or pattern
constraints): the strict schema shapes the answer, and the full pydantic
model, validated afterwards, enforces the rules.
"""

from __future__ import annotations

import copy
from typing import Any

from pydantic import BaseModel

_DROP = ("default", "title")


def _strict(node: Any) -> Any:
    if isinstance(node, dict):
        out = {
            # Inside "properties" the keys are field names (a field may be called "title").
            k: (
                {name: _strict(sub) for name, sub in v.items()} if k == "properties" else _strict(v)
            )
            for k, v in node.items()
            if k not in _DROP
        }
        if out.get("type") == "object" and "properties" in out:
            out["required"] = list(out["properties"])
            out["additionalProperties"] = False
        return out
    if isinstance(node, list):
        return [_strict(item) for item in node]
    return node


def strict_schema(model: type[BaseModel]) -> dict[str, Any]:
    """The model's JSON schema, transformed for strict structured outputs."""
    schema: dict[str, Any] = _strict(copy.deepcopy(model.model_json_schema()))
    return schema
