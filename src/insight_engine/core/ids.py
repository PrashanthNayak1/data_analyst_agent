"""Time-ordered UUIDs (UUIDv7, RFC 9562).

Why UUIDv7 for primary keys instead of random UUIDv4 or integers:
* Globally unique without a central counter (safe across tenants, services, imports).
* Not guessable like sequential integers (``/datasets/42`` invites ``/datasets/43``).
* The first 48 bits are a millisecond timestamp, so new IDs sort after old ones.
  B-tree indexes then grow at the "right edge" instead of random insertions,
  which keeps inserts fast and indexes compact - a real problem with UUIDv4.

Python 3.13's ``uuid`` module has no ``uuid7`` (added in 3.14), so we build it.
Layout (128 bits): 48-bit Unix ms timestamp | 4-bit version (7) | 12 random bits |
2-bit variant (10) | 62 random bits.
"""

from __future__ import annotations

import os
import threading
import time
import uuid

_lock = threading.Lock()
_last_ms = 0
_last_counter = 0


def uuid7() -> uuid.UUID:
    """Return a new UUIDv7, monotonically increasing within this process.

    If two IDs are created in the same millisecond, the 12 "rand_a" bits are
    used as a counter so ordering is still preserved (RFC 9562, method 1).
    """
    global _last_ms, _last_counter
    with _lock:
        now_ms = time.time_ns() // 1_000_000
        if now_ms <= _last_ms:
            now_ms = _last_ms
            _last_counter += 1
            if _last_counter > 0xFFF:  # counter exhausted: move to the next ms
                now_ms += 1
                _last_counter = int.from_bytes(os.urandom(2)) & 0x3FF
        else:
            # Start each millisecond at a random value in the lower half so the
            # counter has room to grow.
            _last_counter = int.from_bytes(os.urandom(2)) & 0x3FF
        _last_ms = now_ms
        counter = _last_counter

    rand_b = int.from_bytes(os.urandom(8)) & ((1 << 62) - 1)
    value = (
        (now_ms & ((1 << 48) - 1)) << 80
        | 0x7 << 76  # version 7
        | counter << 64
        | 0b10 << 62  # RFC 9562 variant
        | rand_b
    )
    return uuid.UUID(int=value)


def uuid7_timestamp_ms(value: uuid.UUID) -> int:
    """Extract the millisecond timestamp embedded in a UUIDv7."""
    return value.int >> 80
