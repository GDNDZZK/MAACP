# SPDX-License-Identifier: AGPL-3.0-only
"""OperProgress (干员养成) TaskSpec and EventParser.

Strictly aligned with MCP_SPEC.md §5.1–§5.3.
"""

from __future__ import annotations

import copy
import json
from functools import lru_cache
from pathlib import Path
from typing import Any, ClassVar

from maacp.core.enums import AsstMsg
from maacp.tasks.base import EventParser, SemanticEvent, TaskSpec, TaskType

_SCHEMA_PATH = Path(__file__).resolve().parent / "schemas" / "OperProgress.json"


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


class OperProgressEventParser(EventParser):
    """Stateful event parser for `OperProgress` runs."""

    def __init__(self) -> None:
        self._plan_results: dict[str, dict[str, Any]] = {}
        self._active_name: str | None = None
        self._steps: list[str] = []
        self._chain_completed_cleanly: bool = False
        self._last_error: str | None = None

    def _plan_key(self, name: str, role: str | None = None) -> str:
        return f"{name}::{role}" if role else name

    def _ensure_entry(self, name: str, role: str | None = None) -> dict[str, Any]:
        key = self._plan_key(name, role)
        if key not in self._plan_results:
            entry: dict[str, Any] = {"name": name, "done": False}
            if role is not None:
                entry["role"] = role
            self._plan_results[key] = entry
        return self._plan_results[key]

    def feed(self, msg: int, details: dict[str, Any], ts: str) -> list[SemanticEvent]:
        events: list[SemanticEvent] = []

        if msg == AsstMsg.SubTaskStart:
            task_name, exec_times = _extract_process_task(details)
            if task_name and task_name.startswith("OperProgress"):
                self._steps.append(task_name)
                events.append(
                    SemanticEvent(
                        kind="step",
                        text=f"OperProgress: {task_name}",
                        data={"task": task_name, "exec_times": exec_times},
                        ts=ts,
                    )
                )
            return events

        if msg == AsstMsg.SubTaskExtraInfo:
            what = str(details.get("what") or "")
            extra = details.get("details")
            extra_dict = extra if isinstance(extra, dict) else {}
            name = extra_dict.get("name") or details.get("name")
            role = extra_dict.get("role") or details.get("role")
            role_str = str(role) if isinstance(role, str) and role else None

            if what in {"OperProgressPlanStart", "OperProgressStart"} and isinstance(name, str):
                self._active_name = self._plan_key(name, role_str)
                self._ensure_entry(name, role_str)
                events.append(
                    SemanticEvent(
                        kind="oper_progress.plan_start",
                        text=f"开始养成：{name}",
                        data={"name": name, **({"role": role_str} if role_str else {})},
                        ts=ts,
                    )
                )
            elif what in {"OperProgressPlanDone", "OperProgressDone"} and isinstance(name, str):
                entry = self._ensure_entry(name, role_str)
                entry["done"] = True
                events.append(
                    SemanticEvent(
                        kind="oper_progress.plan_done",
                        text=f"完成养成：{name}",
                        data={"name": name, **({"role": role_str} if role_str else {})},
                        ts=ts,
                    )
                )
            elif what == "OperProgressError":
                err_msg = str(
                    extra_dict.get("error")
                    or extra_dict.get("reason")
                    or extra_dict.get("message")
                    or "OperProgress error"
                )
                self._last_error = err_msg
                if isinstance(name, str) and name:
                    entry = self._ensure_entry(name, role_str)
                    entry["done"] = False
                    entry["error"] = err_msg
                elif self._active_name and self._active_name in self._plan_results:
                    self._plan_results[self._active_name]["done"] = False
                    self._plan_results[self._active_name]["error"] = err_msg
                events.append(
                    SemanticEvent(
                        kind="oper_progress.error",
                        text=f"养成失败：{err_msg}",
                        data=dict(extra_dict),
                        ts=ts,
                    )
                )
            return events

        if msg in (AsstMsg.SubTaskError, AsstMsg.TaskChainError):
            extra = details.get("details")
            extra_dict = extra if isinstance(extra, dict) else {}
            err_msg = str(
                details.get("error")
                or details.get("what")
                or extra_dict.get("reason")
                or extra_dict.get("message")
                or details.get("subtask")
                or "OperProgress failed"
            )
            self._last_error = err_msg
            name = extra_dict.get("name")
            role = extra_dict.get("role")
            role_str = str(role) if isinstance(role, str) and role else None
            if isinstance(name, str) and name:
                entry = self._ensure_entry(name, role_str)
                entry["done"] = False
                entry["error"] = err_msg
            elif self._active_name and self._active_name in self._plan_results:
                self._plan_results[self._active_name]["done"] = False
                self._plan_results[self._active_name]["error"] = err_msg
            return events

        if msg == AsstMsg.TaskChainCompleted:
            if self._last_error is None:
                self._chain_completed_cleanly = True
            return events

        return events

    def progress(self) -> dict[str, Any]:
        done_count = sum(1 for item in self._plan_results.values() if item.get("done"))
        return {
            "plans_done": done_count,
            "steps_count": len(self._steps),
        }

    def state(self) -> dict[str, Any]:
        return {
            "plan_results": copy.deepcopy(self._plan_results),
            "steps": list(self._steps),
            "chain_completed_cleanly": self._chain_completed_cleanly,
            "last_error": self._last_error,
        }


class OperProgressTaskSpec(TaskSpec):
    """Specification for the `OperProgress` MaaCore task."""

    type: ClassVar[TaskType] = "OperProgress"
    title: ClassVar[str] = "干员养成"
    long_running: ClassVar[bool] = True
    summary_fields: ClassVar[tuple[str, ...]] = ("plans",)

    def schema(self) -> dict[str, Any]:
        return copy.deepcopy(_load_schema())

    def examples(self) -> list[dict[str, Any]]:
        return [
            {
                "plans": [
                    {
                        "name": "银灰",
                        "elite": 2,
                        "skill_level": 7,
                        "skill_mastery": [0, 0, 3],
                    },
                    {
                        "name": "阿米娅",
                        "role": "Caster",
                        "elite": 2,
                    },
                ]
            }
        ]

    def notes(self) -> list[str]:
        return [
            "会消耗龙门币与养成材料，执行前请确认计划内容。",
            "干员名称对应多个职业（如阿米娅）时必须提供 role。",
            "MaaCore 在 OperProgress 运行中拒绝 set_params，所有参数均为运行中不可变。",
        ]

    def new_parser(self) -> EventParser:
        return OperProgressEventParser()

    def summarize(
        self,
        parser_state: dict[str, Any],
        common: dict[str, Any],
    ) -> dict[str, Any]:
        raw_params = common.get("params")
        params: dict[str, Any] = raw_params if isinstance(raw_params, dict) else {}
        raw_plans = params.get("plans") if isinstance(params.get("plans"), list) else []
        raw_plan_results = parser_state.get("plan_results")
        plan_results: dict[str, Any] = (
            raw_plan_results if isinstance(raw_plan_results, dict) else {}
        )
        chain_ok = (
            bool(parser_state.get("chain_completed_cleanly"))
            and common.get("status") == "succeeded"
        )
        last_error = parser_state.get("last_error")
        if last_error is None and isinstance(common.get("errors"), list) and common["errors"]:
            first_err = common["errors"][0]
            if isinstance(first_err, dict):
                last_error = first_err.get("message") or first_err.get("what")

        summarized: list[dict[str, Any]] = []
        error_assigned = False
        if raw_plans:
            for plan in raw_plans:
                if not isinstance(plan, dict):
                    continue
                name = str(plan.get("name", ""))
                role = str(plan["role"]) if isinstance(plan.get("role"), str) else None
                key_with_role = f"{name}::{role}" if role else name
                obs = plan_results.get(key_with_role) or plan_results.get(name) or {}

                entry: dict[str, Any] = {"name": name}
                if role is not None:
                    entry["role"] = role
                if "done" in obs:
                    entry["done"] = bool(obs["done"])
                else:
                    entry["done"] = chain_ok
                if obs.get("error"):
                    entry["error"] = str(obs["error"])
                    error_assigned = True
                summarized.append(entry)

            if not error_assigned and last_error is not None and common.get("status") == "failed":
                for entry in summarized:
                    if not entry["done"]:
                        entry["error"] = str(last_error)
                        break
        else:
            for obs in plan_results.values():
                if not isinstance(obs, dict):
                    continue
                entry = {"name": str(obs.get("name", "")), "done": bool(obs.get("done", False))}
                if obs.get("role") is not None:
                    entry["role"] = str(obs["role"])
                if obs.get("error") is not None:
                    entry["error"] = str(obs["error"])
                summarized.append(entry)

        return {"plans": summarized}


__all__ = [
    "OperProgressEventParser",
    "OperProgressTaskSpec",
]
