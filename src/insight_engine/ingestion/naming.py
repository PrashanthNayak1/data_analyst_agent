"""Safe, predictable SQL names for columns, tables and views.

Source column names are arbitrary ("Unit Price (€)", "", "2026 Sales",
duplicate "Region"). Warehouse names must be valid, unique PostgreSQL
identifiers of at most 63 bytes. The original name is kept in metadata
(``dataset_columns.source_name``) so users still see what they uploaded.

All SQL built from these names still uses ``psycopg.sql.Identifier``
quoting: normalisation is for usability, quoting is for safety.
"""

from __future__ import annotations

import re
import unicodedata
import uuid

MAX_IDENTIFIER = 55  # leaves room for de-duplication suffixes within 63 bytes
_NON_WORD = re.compile(r"[^a-z0-9]+")


def normalize_identifier(raw: str, *, fallback: str) -> str:
    """``"Unit Price (€)"`` -> ``"unit_price"``; ``"2026 Sales"`` -> ``"c_2026_sales"``."""
    ascii_text = unicodedata.normalize("NFKD", raw).encode("ascii", "ignore").decode()
    name = _NON_WORD.sub("_", ascii_text.lower()).strip("_")
    if not name:
        return fallback
    if name[0].isdigit():
        name = f"c_{name}"
    return name[:MAX_IDENTIFIER].rstrip("_")


def column_names(raw_headers: list[str]) -> list[str]:
    """Normalise and de-duplicate header cells, preserving order."""
    seen: dict[str, int] = {}
    result: list[str] = []
    for index, raw in enumerate(raw_headers, start=1):
        base = normalize_identifier(raw, fallback=f"column_{index}")
        name = base
        while name in seen:
            seen[base] += 1
            name = f"{base}_{seen[base]}"
        seen[name] = 1
        seen.setdefault(base, 1)
        result.append(name)
    return result


def dataset_table_name(dataset_id: uuid.UUID, version_no: int) -> str:
    # The last 12 hex digits of a UUIDv7 are random (the first are a timestamp).
    return f"ds_{dataset_id.hex[-12:]}_v{version_no}"


QUERY_ROLE = "ie_query"
"""Login role for analytical queries; switches to one reader role per query (D-24)."""


def reader_role_for(warehouse_schema: str) -> str:
    """``wh_acme`` -> ``ie_reader_acme``: the read-only role for one organisation."""
    return "ie_reader_" + warehouse_schema.removeprefix("wh_")
