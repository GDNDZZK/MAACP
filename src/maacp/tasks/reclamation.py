# SPDX-License-Identifier: AGPL-3.0-only
"""Reclamation (Reclamation Algorithm / 生息演算) TaskSpec and EventParser.

Strictly aligned with MCP_SPEC.md §5.1–§5.3 and verification item V10.
"""

from __future__ import annotations

import copy
import json
from collections.abc import Collection
from functools import lru_cache
from pathlib import Path
from typing import Any, ClassVar

from maacp.core.enums import AsstMsg
from maacp.tasks.base import EventParser, SemanticEvent, TaskSpec, TaskType

_SCHEMA_PATH = Path(__file__).resolve().parent / "schemas" / "Reclamation.json"

# Key ProcessTask names per MCP_SPEC.md §5.3 & IMPLEMENTATION_PLAN V10
KEY_TASKS: dict[str, tuple[str, ...]] = {
    "loops": (
        "ReclamationAlgorithmStart",
        "ReclamationStart",
        "ReclamationEnter",
        "ReclamationLoopStart",
    ),
    "crafted": (
        "ReclamationCraftConfirm",
        "ReclamationToolCraft",
        "ReclamationCraftTool",
    ),
}


@lru_cache(maxsize=1)
def _load_schema() -> dict[str, Any]:
    return json.loads(_SCHEMA_PATH.read_text(encoding="utf-8"))


def _extract_process_task(details: dict[str, Any]) -> tuple[str | None, int]:
    subtask = details.get("subtask") or details.get("class")
    inner = details.get("details")
    if subtask == "ProcessTask":
        if isinstance(inner, dict):
            task = inner.get("task")
            exec_times = inner.get("exec_times", 1)
            return (str(task) if isinstance(task, str) and task else None), int(exec_times or 1)
        task = details.get("task")
        exec_times = details.get("exec_times", 1)
        return (str(task) if isinstance(task, str) and task else None), int(exec_times or 1)
    if subtask is None and isinstance(inner, dict) and isinstance(inner.get("task"), str):
        return str(inner["task"]), int(inner.get("exec_times", 1) or 1)
    return None, 1


def _matches_group(task_name: str, prefixes: tuple[str, ...]) -> bool:
    return any(task_name == name or task_name.startswith(f"{name}@") for name in prefixes)


class ReclamationEventParser(EventParser):
    """Stateful event parser for `Reclamation` runs."""

    def __init__(self, *, missing_key_groups: Collection[str] = ()) -> None:
        self._missing_key_groups: frozenset[str] = frozenset(missing_key_groups)
        self._loops: int = 0
        self._crafted: int = 0

    def feed(self, msg: int, details: dict[str, Any], ts: str) -> list[SemanticEvent]:
        events: list[SemanticEvent] = []
        if msg == AsstMsg.SubTaskStart:
            task_name, exec_times = _extract_process_task(details)
            if not task_name:
                return events

            if _matches_group(task_name, KEY_TASKS["loops"]):
                self._loops += 1
                events.append(
                    SemanticEvent(
                        kind="step",
                        text=f"Reclamation 循环 #{self._loops}: {task_name}",
                        data={"task": task_name, "exec_times": exec_times},
                        ts=ts,
                    )
                )
            elif _matches_group(task_name, KEY_TASKS["crafted"]):
                self._crafted += 1
                events.append(
                    SemanticEvent(
                        kind="step",
                        text=f"Reclamation 制造 #{self._crafted}: {task_name}",
                        data={"task": task_name, "exec_times": exec_times},
                        ts=ts,
                    )
                )
            return events

        if msg == AsstMsg.SubTaskExtraInfo:
            what = str(details.get("what") or "")
            extra = details.get("details")
            extra_dict = extra if isinstance(extra, dict) else {}
            if what == "ReclamationCraft":
                count = int(extra_dict.get("count", 1) or 1)
                self._crafted += max(0, count)
                events.append(
                    SemanticEvent(
                        kind="reclamation.craft",
                        text=f"生息演算制造道具 ×{count}",
                        data=dict(extra_dict),
                        ts=ts,
                    )
                )
        return events

    def progress(self) -> dict[str, Any]:
        return {
            "loops": None if "loops" in self._missing_key_groups else self._loops,
            "crafted": None if "crafted" in self._missing_key_groups else self._crafted,
        }

    def state(self) -> dict[str, Any]:
        return {
            "loops": None if "loops" in self._missing_key_groups else self._loops,
            "crafted": None if "crafted" in self._missing_key_groups else self._crafted,
        }


class ReclamationTaskSpec(TaskSpec):
    """Specification for the `Reclamation` MaaCore task."""

    type: ClassVar[TaskType] = "Reclamation"
    title: ClassVar[str] = "生息演算"
    long_running: ClassVar[bool] = True
    summary_fields: ClassVar[tuple[str, ...]] = ("theme", "mode", "loops", "crafted")

    def __init__(self, *, missing_key_groups: Collection[str] = ()) -> None:
        self._missing_key_groups: frozenset[str] = frozenset(missing_key_groups)

    def schema(self) -> dict[str, Any]:
        return copy.deepcopy(_load_schema())

    def examples(self) -> list[dict[str, Any]]:
        return [
            {
                "theme": "Tales",
                "mode": 0,
                "tools_to_craft": ["荧光棒"],
                "num_craft_batches": 16,
            },
            {
                "theme": "RelaunchAnchor",
                "mode": 16,
                "clear_store": False,
            },
        ]

    def notes(self) -> list[str]:
        return [
            "所有字段均支持运行中通过 run_update_params 修改。",
            "Tales / Fire 主题使用 mode 0 或 1；RelaunchAnchor 主题使用 mode 16 / 32 / 48。",
        ]

    def new_parser(self) -> EventParser:
        return ReclamationEventParser(missing_key_groups=self._missing_key_groups)

    def summarize(
        self,
        parser_state: dict[str, Any],
        common: dict[str, Any],
    ) -> dict[str, Any]:
        raw_params = common.get("params")
        params: dict[str, Any] = raw_params if isinstance(raw_params, dict) else {}
        missing_from_common = common.get("missing_key_groups")
        missing: set[str] = set(self._missing_key_groups)
        if isinstance(missing_from_common, Collection) and not isinstance(
            missing_from_common, (str, bytes)
        ):
            missing.update(str(x) for x in missing_from_common)
        loops = None if "loops" in missing else parser_state.get("loops", 0)
        crafted = None if "crafted" in missing else parser_state.get("crafted", 0)
        return {
            "theme": str(params.get("theme", "Tales")),
            "mode": int(params.get("mode", 0)),
            "loops": loops,
            "crafted": crafted,
        }


__all__ = [
    "KEY_TASKS",
    "ReclamationEventParser",
    "ReclamationTaskSpec",
]
