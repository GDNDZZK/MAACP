# SPDX-License-Identifier: AGPL-3.0-only
"""SSSCopilot (保全派驻自动抄作业) TaskSpec and EventParser.

Strictly aligned with MCP_SPEC.md §5.1–§5.3 and §7.2 rule 10.
"""

from __future__ import annotations

import copy
import json
from functools import lru_cache
from pathlib import Path
from typing import Any, ClassVar

from maacp.core.enums import AsstMsg
from maacp.errors import WarningDict
from maacp.tasks.base import (
    EventParser,
    PrepareContext,
    PreparedTask,
    SemanticEvent,
    TaskSpec,
    TaskType,
)
from maacp.tasks.copilot import validate_and_materialize_copilot

_SCHEMA_PATH = Path(__file__).resolve().parent / "schemas" / "SSSCopilot.json"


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


class SSSCopilotEventParser(EventParser):
    """Stateful event parser for `SSSCopilot` runs."""

    def __init__(self) -> None:
        self._stage_name: str | None = None
        self._loops_done: int = 0
        self._result: str = "unknown"
        self._had_error: bool = False

    def feed(self, msg: int, details: dict[str, Any], ts: str) -> list[SemanticEvent]:
        events: list[SemanticEvent] = []

        if msg == AsstMsg.SubTaskStart:
            task_name, exec_times = _extract_process_task(details)
            if not task_name:
                return events
            if task_name in {"MissionCompletedFlag", "SSSMissionCompleted", "SSSCopilotCompleted"}:
                self._loops_done += 1
                self._result = "win"
                events.append(
                    SemanticEvent(
                        kind="step",
                        text=f"SSSCopilot 阶段完成（第 {self._loops_done} 次）",
                        data={"task": task_name, "exec_times": exec_times},
                        ts=ts,
                    )
                )
            elif task_name in {"MissionFailedFlag", "SSSMissionFailed"}:
                self._had_error = True
                self._result = "fail"
                events.append(
                    SemanticEvent(
                        kind="step",
                        text="SSSCopilot 战斗失败",
                        data={"task": task_name, "exec_times": exec_times},
                        ts=ts,
                    )
                )
            return events

        if msg == AsstMsg.SubTaskExtraInfo:
            what = str(details.get("what") or "")
            extra = details.get("details")
            extra_dict = extra if isinstance(extra, dict) else {}
            if what == "StageInfo":
                stage_name = str(
                    extra_dict.get("name")
                    or extra_dict.get("stage_name")
                    or details.get("name")
                    or ""
                )
                if stage_name:
                    self._stage_name = stage_name
                events.append(
                    SemanticEvent(
                        kind="sss_copilot.stage_info",
                        text=f"保全派驻加载：{stage_name}",
                        data={"stage_name": stage_name},
                        ts=ts,
                    )
                )
            elif what in {"StageInfoError", "UnsupportedLevel"}:
                self._had_error = True
                self._result = "fail"
                events.append(
                    SemanticEvent(
                        kind=f"sss_copilot.{what.lower()}",
                        text=f"保全派驻关卡异常：{what}",
                        data=dict(extra_dict),
                        ts=ts,
                    )
                )
            return events

        if msg in (AsstMsg.SubTaskError, AsstMsg.TaskChainError):
            self._had_error = True
            self._result = "fail"
            return events

        if msg == AsstMsg.TaskChainCompleted:
            if not self._had_error and self._result == "unknown":
                self._result = "win"
                if self._loops_done == 0:
                    self._loops_done = 1
            return events

        return events

    def progress(self) -> dict[str, Any]:
        return {
            "stage_name": self._stage_name,
            "loops_done": self._loops_done,
            "result": self._result,
        }

    def state(self) -> dict[str, Any]:
        return {
            "stage_name": self._stage_name,
            "loops_done": self._loops_done,
            "result": self._result,
        }


class SSSCopilotTaskSpec(TaskSpec):
    """Specification for the `SSSCopilot` MaaCore task."""

    type: ClassVar[TaskType] = "SSSCopilot"
    title: ClassVar[str] = "保全派驻自动抄作业"
    long_running: ClassVar[bool] = True
    summary_fields: ClassVar[tuple[str, ...]] = ("stage_name", "loops_done", "result")

    def schema(self) -> dict[str, Any]:
        return copy.deepcopy(_load_schema())

    def examples(self) -> list[dict[str, Any]]:
        return [
            {
                "copilot_ref": "cop_01JEXAMPLE0000000000000001",
                "loop_times": 2,
            },
        ]

    def notes(self) -> list[str]:
        return [
            (
                "filename / copilot_ref / copilot_json 三选一，"
                "prepare 阶段按 kind=sss 执行纯白名单校验。"
            ),
            "loop_times 支持运行中通过 run_update_params 修改。",
        ]

    def prepare(self, params: dict[str, Any], ctx: PrepareContext) -> PreparedTask:
        validated = self.validate(params)
        warnings: list[WarningDict] = self.warnings(validated)
        ext_keys = set(self.maacp_extensions)
        core_params: dict[str, Any] = {
            k: copy.deepcopy(v) for k, v in validated.items() if k not in ext_keys
        }

        if "copilot_ref" in validated:
            out_path, res, meta = validate_and_materialize_copilot(
                ctx,
                kind="sss",
                copilot_ref=str(validated["copilot_ref"]),
                prefix="sss_copilot",
            )
        elif "copilot_json" in validated:
            out_path, res, meta = validate_and_materialize_copilot(
                ctx,
                kind="sss",
                copilot_json=validated["copilot_json"],
                prefix="sss_copilot",
            )
        else:
            out_path, res, meta = validate_and_materialize_copilot(
                ctx,
                kind="sss",
                filename=str(validated["filename"]),
                prefix="sss_copilot",
            )

        warnings.extend(res.warnings)
        core_params["filename"] = str(out_path)

        return PreparedTask(
            core_type=self.type,
            core_params=core_params,
            effective_params=validated,
            warnings=warnings,
            temp_files=[out_path],
            metadata={"stage_name": meta.get("stage_name"), "copilot_meta": meta},
        )

    def new_parser(self) -> EventParser:
        return SSSCopilotEventParser()

    def summarize(
        self,
        parser_state: dict[str, Any],
        common: dict[str, Any],
    ) -> dict[str, Any]:
        raw_meta = common.get("metadata")
        metadata: dict[str, Any] = raw_meta if isinstance(raw_meta, dict) else {}
        stage_name = parser_state.get("stage_name") or metadata.get("stage_name")
        return {
            "stage_name": str(stage_name) if stage_name is not None else None,
            "loops_done": int(parser_state.get("loops_done", 0)),
            "result": str(parser_state.get("result", "unknown")),
        }


__all__ = [
    "SSSCopilotEventParser",
    "SSSCopilotTaskSpec",
]
