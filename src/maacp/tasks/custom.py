# SPDX-License-Identifier: AGPL-3.0-only
"""Custom (自定义任务) TaskSpec and EventParser.

Strictly aligned with MCP_SPEC.md §0.3 and §5.1–§5.3.
"""

from __future__ import annotations

import copy
import json
from functools import lru_cache
from pathlib import Path
from typing import Any, ClassVar

from maacp.core.enums import AsstMsg
from maacp.errors import WarningDict
from maacp.tasks.base import EventParser, SemanticEvent, TaskSpec, TaskType
from maacp.tasks.policy import (
    POLICY_STONE_GACHA,
    check_custom_policy_warnings,
    find_gacha_task_names,
)

_SCHEMA_PATH = Path(__file__).resolve().parent / "schemas" / "Custom.json"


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


class CustomEventParser(EventParser):
    """Stateful event parser for `Custom` runs."""

    def __init__(self) -> None:
        self._executed_tasks: list[str] = []

    def feed(self, msg: int, details: dict[str, Any], ts: str) -> list[SemanticEvent]:
        events: list[SemanticEvent] = []
        if msg == AsstMsg.SubTaskStart:
            task_name, exec_times = _extract_process_task(details)
            if task_name:
                if task_name not in self._executed_tasks:
                    self._executed_tasks.append(task_name)
                events.append(
                    SemanticEvent(
                        kind="step",
                        text=f"Custom: {task_name}",
                        data={"task": task_name, "exec_times": exec_times},
                        ts=ts,
                    )
                )
        elif msg == AsstMsg.SubTaskExtraInfo:
            what = str(details.get("what") or "")
            if what:
                extra = details.get("details")
                extra_dict = extra if isinstance(extra, dict) else {}
                events.append(
                    SemanticEvent(
                        kind=f"custom.{what.lower()}",
                        text=f"Custom 信息：{what}",
                        data=dict(extra_dict),
                        ts=ts,
                    )
                )
        return events

    def progress(self) -> dict[str, Any]:
        return {"executed_tasks": list(self._executed_tasks)}

    def state(self) -> dict[str, Any]:
        return {"executed_tasks": list(self._executed_tasks)}


class CustomTaskSpec(TaskSpec):
    """Specification for the `Custom` MaaCore task."""

    type: ClassVar[TaskType] = "Custom"
    title: ClassVar[str] = "自定义任务"
    long_running: ClassVar[bool] = True
    summary_fields: ClassVar[tuple[str, ...]] = ("task_names", "gacha_requested")

    def schema(self) -> dict[str, Any]:
        doc = copy.deepcopy(_load_schema())
        # Guarantee verbatim POLICY_STONE_GACHA from policy constant (MCP_SPEC.md §0.3)
        top_desc = str(doc.get("description") or "")
        if POLICY_STONE_GACHA not in top_desc:
            doc["description"] = f"{top_desc} {POLICY_STONE_GACHA}".strip()

        props = doc.get("properties")
        if isinstance(props, dict) and isinstance(props.get("task_names"), dict):
            tn_desc = str(props["task_names"].get("description") or "")
            if POLICY_STONE_GACHA not in tn_desc:
                props["task_names"]["description"] = f"{tn_desc} {POLICY_STONE_GACHA}".strip()
        return doc

    def warnings(self, params: dict[str, Any]) -> list[WarningDict]:
        result = super().warnings(params)
        result.extend(check_custom_policy_warnings(params))
        return result

    def examples(self) -> list[dict[str, Any]]:
        return [
            {
                "task_names": ["MiniGame@SecretFront@Begin@EndingA"],
            },
            {
                "task_names": ["EventShopBuy"],
                "params": {
                    "event_shop": {"blacklist": ["家具零件"]},
                },
            },
            {
                "task_names": ["PixelPaint"],
                "params": {
                    "pixel_paint": {
                        "groups": [{"color": 1, "points": [[0, 0], [1, 0]]}],
                        "swipe": True,
                        "grid_delay": 50,
                    }
                },
            },
        ]

    def notes(self) -> list[str]:
        return [
            POLICY_STONE_GACHA,
            (
                "当 task_names 含抽卡类任务（GachaOnce / GachaTenTimes / 含 Gacha）时，"
                "服务端附带 GACHA_REQUESTED 告警且绝不阻断。"
            ),
        ]

    def new_parser(self) -> EventParser:
        return CustomEventParser()

    def summarize(
        self,
        parser_state: dict[str, Any],
        common: dict[str, Any],
    ) -> dict[str, Any]:
        raw_params = common.get("params")
        params: dict[str, Any] = raw_params if isinstance(raw_params, dict) else {}
        raw_names = params.get("task_names")
        task_names = (
            [str(x) for x in raw_names]
            if isinstance(raw_names, list)
            else list(parser_state.get("executed_tasks", []))
        )
        gacha_requested = bool(find_gacha_task_names({"task_names": task_names}))
        return {
            "task_names": task_names,
            "gacha_requested": gacha_requested,
        }


__all__ = [
    "CustomEventParser",
    "CustomTaskSpec",
    "find_gacha_task_names",
]
