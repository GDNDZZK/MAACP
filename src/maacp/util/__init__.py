# SPDX-License-Identifier: AGPL-3.0-only
"""Shared low-level utilities for MAACP."""

from __future__ import annotations

from maacp.util.atomic import (
    atomic_write_bytes,
    atomic_write_json,
    atomic_write_text,
    set_secure_permissions,
)
from maacp.util.platform import (
    ArchName,
    OsName,
    PlatformInfo,
    format_iso_utc,
    get_platform_info,
    normalize_arch,
    normalize_os,
    parse_iso_utc,
    utc_now,
    utc_now_iso,
)
from maacp.util.proc import (
    is_pid_matching,
    reap_popen,
    subprocess_no_window_kwargs,
    terminate_process_tree,
)
from maacp.util.ratelimit import AsyncTokenBucket
from maacp.util.ulid import (
    MonotonicULIDGenerator,
    is_valid_ulid,
    new_prefixed_id,
    new_ulid,
)

__all__ = [
    "ArchName",
    "AsyncTokenBucket",
    "MonotonicULIDGenerator",
    "OsName",
    "PlatformInfo",
    "atomic_write_bytes",
    "atomic_write_json",
    "atomic_write_text",
    "format_iso_utc",
    "get_platform_info",
    "is_pid_matching",
    "is_valid_ulid",
    "new_prefixed_id",
    "new_ulid",
    "normalize_arch",
    "normalize_os",
    "parse_iso_utc",
    "reap_popen",
    "set_secure_permissions",
    "subprocess_no_window_kwargs",
    "terminate_process_tree",
    "utc_now",
    "utc_now_iso",
]
