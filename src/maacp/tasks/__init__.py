# SPDX-License-Identifier: AGPL-3.0-only
"""MaaCore task specifications and mandatory policy constants."""

from __future__ import annotations

from maacp.tasks.base import (
    ALL_TASK_TYPES,
    EventParser,
    PrepareContext,
    PreparedTask,
    SemanticEvent,
    TaskRegistryProtocol,
    TaskSpec,
    TaskType,
)
from maacp.tasks.policy import (
    POLICY_DEVICE_CONTROL,
    POLICY_STONE_GACHA,
    POLICY_UNTRUSTED_AUTHOR_TEXT,
    SERVER_INSTRUCTIONS,
)

__all__ = [
    "ALL_TASK_TYPES",
    "POLICY_DEVICE_CONTROL",
    "POLICY_STONE_GACHA",
    "POLICY_UNTRUSTED_AUTHOR_TEXT",
    "SERVER_INSTRUCTIONS",
    "EventParser",
    "PrepareContext",
    "PreparedTask",
    "SemanticEvent",
    "TaskRegistryProtocol",
    "TaskSpec",
    "TaskType",
]
