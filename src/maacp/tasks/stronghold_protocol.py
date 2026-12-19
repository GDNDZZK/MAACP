# SPDX-License-Identifier: AGPL-3.0-only
"""StrongholdProtocol (卫戍协议) TaskSpec and EventParser.

Strictly aligned with MCP_SPEC.md §5.1–§5.3 and verification items V6 & V10.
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

_SCHEMA_PATH = Path(__file__).resolve().parent / "schemas" / "StrongholdProtocol.json"

# Key ProcessTask names per MCP_SPEC.md §5.3 & IMPLEMENTATION_PLAN V10
KEY_TASKS: dict[str, tuple[str, ...]] = {
    "wins": (
        "StrongholdProtocolWin",
        "StrongholdWin",
        "StrongholdMissionCompleted",
        "MissionCompletedFlag",
    ),
    "attempts": (
        "StrongholdProtocolStart",
        "StrongholdStart",
        "StrongholdEnter",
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


class StrongholdProtocolEventParser(EventParser):
    """Stateful event parser for `StrongholdProtocol` runs."""

    def __init__(self, *, missing_key_groups: Collection[str] = ()) -> None:
        self._missing_key_groups: frozenset[str] = frozenset(missing_key_groups)
        self._wins: int = 0
        self._attempts: int = 0

    def feed(self, msg: int, details: dict[str, Any], ts: str) -> list[SemanticEvent]:
        events: list[SemanticEvent] = []
        if msg == AsstMsg.SubTaskStart:
            task_name, exec_times = _extract_process_task(details)
            if not task_name:
                return events

            if _matches_group(task_name, KEY_TASKS["attempts"]):
                self._attempts += 1
                events.append(
                    SemanticEvent(
                        kind="step",
                        text=f"StrongholdProtocol 尝试 #{self._attempts}: {task_name}",
                        data={"task": task_name, "exec_times": exec_times},
                        ts=ts,
                    )
                )
            elif _matches_group(task_name, KEY_TASKS["wins"]):
                self._wins += 1
                events.append(
                    SemanticEvent(
                        kind="step",
                        text=f"StrongholdProtocol 胜利 #{self._wins}: {task_name}",
                        data={"task": task_name, "exec_times": exec_times},
                        ts=ts,
                    )
                )
            return events

        if msg == AsstMsg.SubTaskExtraInfo:
            what = str(details.get("what") or "")
            extra = details.get("details")
            extra_dict = extra if isinstance(extra, dict) else {}
            if what == "StrongholdProtocolResult":
                won = bool(extra_dict.get("win"))
                if won:
                    self._wins += 1
                events.append(
                    SemanticEvent(
                        kind="stronghold_protocol.result",
                        text=f"卫戍协议结算：{'胜利' if won else '失败'}",
                        data=dict(extra_dict),
                        ts=ts,
                    )
                )
        return events

    def progress(self) -> dict[str, Any]:
        return {
            "wins": None if "wins" in self._missing_key_groups else self._wins,
            "attempts": None if "attempts" in self._missing_key_groups else self._attempts,
        }

    def state(self) -> dict[str, Any]:
        return {
            "wins": None if "wins" in self._missing_key_groups else self._wins,
            "attempts": None if "attempts" in self._missing_key_groups else self._attempts,
        }


class StrongholdProtocolTaskSpec(TaskSpec):
    """Specification for the `StrongholdProtocol` (卫戍协议) MaaCore task."""

    type: ClassVar[TaskType] = "StrongholdProtocol"
    title: ClassVar[str] = "卫戍协议"
    long_running: ClassVar[bool] = True
    summary_fields: ClassVar[tuple[str, ...]] = ("mode", "theme", "wins", "attempts")

    def __init__(self, *, missing_key_groups: Collection[str] = ()) -> None:
        self._missing_key_groups: frozenset[str] = frozenset(missing_key_groups)

    def schema(self) -> dict[str, Any]:
        return copy.deepcopy(_load_schema())

    def examples(self) -> list[dict[str, Any]]:
        return [
            {
                "mode": "badge",
                "theme": "Regulation",
                "target": 3,
                "runs": 60,
                "attempts": 0,
            },
            {
                "mode": "score",
            },
        ]

    def notes(self) -> list[str]:
        return [
            "theme / target / runs / attempts 仅在 mode=badge 时生效。",
            "验证项 V6：上游文档未标注运行中可变性，主路径默认全部字段运行中不可变。",
        ]

    def new_parser(self) -> EventParser:
        return StrongholdProtocolEventParser(missing_key_groups=self._missing_key_groups)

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

        wins = None if "wins" in missing else parser_state.get("wins", 0)
        attempts = None if "attempts" in missing else parser_state.get("attempts", 0)
        return {
            "mode": str(params.get("mode", "badge")),
            "theme": str(params.get("theme", "Regulation")),
            "wins": wins,
            "attempts": attempts,
        }


__all__ = [
    "KEY_TASKS",
    "StrongholdProtocolEventParser",
    "StrongholdProtocolTaskSpec",
]
