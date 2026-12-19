# SPDX-License-Identifier: AGPL-3.0-only
"""Run lifecycle management, common semantic event mapping, and run persistence."""

from __future__ import annotations

from maacp.runs.events import (
    CONNECTION_FATAL_WHATS,
    MAX_INFO_DETAILS_BYTES,
    NON_COMPRESSIBLE_KINDS,
    CommonEventState,
    EventCompressor,
    compress_semantic_events,
    extract_process_task_info,
    map_common_event,
    sanitize_params,
    truncate_json_value,
)
from maacp.runs.manager import (
    DEFAULT_PROGRESS_INTERVAL_S,
    MAX_WAIT_TIMEOUT_S,
    CoreBackendRunDriver,
    RunDriverProtocol,
    RunManager,
    deep_merge_params,
)
from maacp.runs.store import (
    MAX_FAILURE_SCREENSHOTS,
    TERMINAL_RUN_STATES,
    RunRecord,
    RunStore,
)

__all__ = [
    "CONNECTION_FATAL_WHATS",
    "DEFAULT_PROGRESS_INTERVAL_S",
    "MAX_FAILURE_SCREENSHOTS",
    "MAX_INFO_DETAILS_BYTES",
    "MAX_WAIT_TIMEOUT_S",
    "NON_COMPRESSIBLE_KINDS",
    "TERMINAL_RUN_STATES",
    "CommonEventState",
    "CoreBackendRunDriver",
    "EventCompressor",
    "RunDriverProtocol",
    "RunManager",
    "RunRecord",
    "RunStore",
    "compress_semantic_events",
    "deep_merge_params",
    "extract_process_task_info",
    "map_common_event",
    "sanitize_params",
    "truncate_json_value",
]
