# SPDX-License-Identifier: AGPL-3.0-only
"""Monotonic Crockford Base32 ULID generator with prefix support."""

from __future__ import annotations

import secrets
import threading
import time

_ENCODING = "0123456789ABCDEFGHJKMNPQRSTVWXYZ"
_ENCODING_SET = frozenset(_ENCODING)
_TIME_LEN = 10
_RAND_LEN = 16
_ULID_LEN = _TIME_LEN + _RAND_LEN
_MAX_RAND = (1 << 80) - 1


def _encode_base32(value: int, length: int) -> str:
    chars = ["0"] * length
    for idx in range(length - 1, -1, -1):
        chars[idx] = _ENCODING[value & 0x1F]
        value >>= 5
    return "".join(chars)


class MonotonicULIDGenerator:
    """Thread-safe monotonic ULID generator.

    Guarantees lexicographical ordering even when multiple IDs are generated
    within the same millisecond by incrementing the 80-bit random component.
    """

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._last_ms: int = -1
        self._last_rand: int = 0

    def generate(self, *, timestamp_ms: int | None = None) -> str:
        """Return a 26-character Crockford Base32 ULID string."""
        with self._lock:
            now_ms = int(time.time() * 1000) if timestamp_ms is None else int(timestamp_ms)
            if now_ms < 0:
                raise ValueError("timestamp_ms must be non-negative")

            if now_ms <= self._last_ms:
                now_ms = self._last_ms
                if self._last_rand >= _MAX_RAND:
                    now_ms += 1
                    self._last_ms = now_ms
                    self._last_rand = secrets.randbits(80)
                else:
                    self._last_rand += 1
            else:
                self._last_ms = now_ms
                self._last_rand = secrets.randbits(80)

            time_part = _encode_base32(now_ms, _TIME_LEN)
            rand_part = _encode_base32(self._last_rand, _RAND_LEN)
            return f"{time_part}{rand_part}"


_DEFAULT_GENERATOR = MonotonicULIDGenerator()


def new_ulid(*, timestamp_ms: int | None = None) -> str:
    """Generate a monotonically increasing 26-character ULID."""
    return _DEFAULT_GENERATOR.generate(timestamp_ms=timestamp_ms)


def new_prefixed_id(prefix: str, *, timestamp_ms: int | None = None) -> str:
    """Generate a prefixed monotonic ULID, e.g. `run_01J...`, `box_01J...`.

    If `prefix` does not end with `_`, an underscore is inserted automatically.
    """
    if not prefix:
        raise ValueError("prefix must be non-empty")
    normalized = prefix if prefix.endswith("_") else f"{prefix}_"
    return f"{normalized}{new_ulid(timestamp_ms=timestamp_ms)}"


def is_valid_ulid(value: str) -> bool:
    """Return True if `value` is a syntactically valid 26-char Crockford Base32 ULID."""
    if len(value) != _ULID_LEN:
        return False
    upper = value.upper()
    if upper[0] > "7":
        # 48-bit timestamp max first character is '7'
        return False
    return all(ch in _ENCODING_SET for ch in upper)


__all__ = [
    "MonotonicULIDGenerator",
    "is_valid_ulid",
    "new_prefixed_id",
    "new_ulid",
]
