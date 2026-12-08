"""UUIDv7 generation follows RFC 9562 and is time-ordered."""

from __future__ import annotations

import time
import uuid

from insight_engine.core.ids import uuid7, uuid7_timestamp_ms


def test_version_and_variant_bits() -> None:
    value = uuid7()

    assert value.version == 7
    assert value.variant == uuid.RFC_4122


def test_embedded_timestamp_is_current_time() -> None:
    before = time.time_ns() // 1_000_000
    value = uuid7()
    after = time.time_ns() // 1_000_000

    assert before <= uuid7_timestamp_ms(value) <= after + 1


def test_ids_are_unique_and_strictly_increasing_even_within_one_millisecond() -> None:
    ids = [uuid7() for _ in range(10_000)]

    assert len(set(ids)) == len(ids)
    assert ids == sorted(ids)
