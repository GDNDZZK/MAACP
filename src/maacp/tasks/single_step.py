# SPDX-License-Identifier: AGPL-3.0-only
"""SingleStep (单步作战) TaskSpec and EventParser.

Strictly aligned with MCP_SPEC.md §4.3, §5.1–§5.3, and §7.2.
"""

from __future__ import annotations

import copy
import json
from collections.abc import Mapping
from functools import lru_cache
from pathlib import Path
from typing import Any, ClassVar

from maacp.copilot.whitelist import check_structure_limits, validate_single_action
from maacp.core.enums import AsstMsg
from maacp.errors import ErrorCode, MaacpError, WarningDict
from maacp.tasks.base import (
    EventParser,
    PrepareContext,
    PreparedTask,
    SemanticEvent,
    TaskSpec,
    TaskType,
)

_SCHEMA_PATH = Path(__file__).resolve().parent / "schemas" / "SingleStep.json"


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


class SingleStepEventParser(EventParser):
    """Stateful event parser for `SingleStep` runs."""

    def __init__(self) -> None:
        self._subtype: str | None = None
        self._actions_pushed: int = 0

    def feed(self, msg: int, details: dict[str, Any], ts: str) -> list[SemanticEvent]:
        events: list[SemanticEvent] = []
        if msg == AsstMsg.SubTaskExtraInfo:
            what = str(details.get("what") or "")
            extra = details.get("details")
            extra_dict = extra if isinstance(extra, dict) else {}
            if what in {"SingleStepAction", "CopilotAction", "ActionExecuted"}:
                self._subtype = "action"
                self._actions_pushed += 1
                events.append(
                    SemanticEvent(
                        kind="single_step.action",
                        text=f"单步动作 #{self._actions_pushed}",
                        data=dict(extra_dict),
                        ts=ts,
                    )
                )
            elif what == "StageInfo":
                self._subtype = self._subtype or "stage"
                stage = extra_dict.get("name") or extra_dict.get("stage_name") or ""
                events.append(
                    SemanticEvent(
                        kind="single_step.stage_info",
                        text=f"单步选关：{stage}",
                        data=dict(extra_dict),
                        ts=ts,
                    )
                )
            elif what in {"StageInfoError", "UnsupportedLevel"}:
                events.append(
                    SemanticEvent(
                        kind=f"single_step.{what.lower()}",
                        text=f"单步作战异常：{what}",
                        data=dict(extra_dict),
                        ts=ts,
                    )
                )
        elif msg == AsstMsg.SubTaskStart:
            task_name, exec_times = _extract_process_task(details)
            if task_name in {"SingleStepAction", "SingleStepStart", "SingleStepStage"}:
                if task_name == "SingleStepAction":
                    self._subtype = "action"
                    self._actions_pushed += 1
                elif task_name == "SingleStepStart":
                    self._subtype = self._subtype or "start"
                elif task_name == "SingleStepStage":
                    self._subtype = self._subtype or "stage"
                events.append(
                    SemanticEvent(
                        kind="step",
                        text=f"SingleStep: {task_name}",
                        data={"task": task_name, "exec_times": exec_times},
                        ts=ts,
                    )
                )
        return events

    def progress(self) -> dict[str, Any]:
        return {
            "subtype": self._subtype,
            "actions_pushed": self._actions_pushed,
        }

    def state(self) -> dict[str, Any]:
        return {
            "subtype": self._subtype,
            "actions_pushed": self._actions_pushed,
        }


class SingleStepTaskSpec(TaskSpec):
    """Specification for the `SingleStep` MaaCore task."""

    type: ClassVar[TaskType] = "SingleStep"
    title: ClassVar[str] = "单步作战"
    long_running: ClassVar[bool] = True
    summary_fields: ClassVar[tuple[str, ...]] = ("subtype", "actions_pushed")
    replace_on_update_fields: ClassVar[frozenset[str]] = frozenset({"details"})

    def schema(self) -> dict[str, Any]:
        return copy.deepcopy(_load_schema())

    def validate_action(self, details: Any) -> tuple[dict[str, Any], list[WarningDict]]:
        """Validate `subtype='action'` details via W7 pure action whitelist.

        Returns `(cleaned_action, warnings)` or raises `MaacpError(VALIDATION_REJECTED)`.
        """
        struct_reasons = check_structure_limits(details)
        if struct_reasons:
            raise MaacpError(
                ErrorCode.VALIDATION_REJECTED,
                "SingleStep action failed structural limits",
                details={"reasons": struct_reasons, "subtype": "action"},
            )
        cleaned, warnings, reasons = validate_single_action(details, path="details")
        if reasons or cleaned is None:
            raise MaacpError(
                ErrorCode.VALIDATION_REJECTED,
                f"SingleStep action rejected ({len(reasons)} issue(s))",
                details={"reasons": reasons, "subtype": "action"},
            )
        return cleaned, warnings

    def prepare(self, params: dict[str, Any], ctx: PrepareContext) -> PreparedTask:
        validated = self.validate(params)
        warnings: list[WarningDict] = self.warnings(validated)
        ext_keys = set(self.maacp_extensions)
        core_params: dict[str, Any] = {
            k: copy.deepcopy(v) for k, v in validated.items() if k not in ext_keys
        }
        core_params.setdefault("type", "copilot")

        if validated.get("subtype") == "action":
            cleaned_action, action_warnings = self.validate_action(validated.get("details"))
            core_params["details"] = cleaned_action
            warnings.extend(action_warnings)

        return PreparedTask(
            core_type=self.type,
            core_params=core_params,
            effective_params=validated,
            warnings=warnings,
        )

    def prepare_update(
        self,
        merged_params: dict[str, Any],
        patch: Mapping[str, Any],
        ctx: PrepareContext,
        *,
        core_params: Mapping[str, Any] | None = None,
    ) -> PreparedTask:
        effective_input = copy.deepcopy(dict(merged_params))
        if "details" in patch:
            effective_input["details"] = copy.deepcopy(patch["details"])

        prepared = super().prepare_update(
            effective_input,
            patch,
            ctx,
            core_params=core_params,
        )
        prepared.core_params.setdefault("type", "copilot")

        if prepared.effective_params.get("subtype") == "action":
            cleaned_action, action_warnings = self.validate_action(
                prepared.effective_params.get("details")
            )
            prepared.core_params["details"] = cleaned_action
            prepared.effective_params["details"] = copy.deepcopy(cleaned_action)
            prepared.warnings.extend(action_warnings)

        return prepared

    def examples(self) -> list[dict[str, Any]]:
        return [
            {
                "type": "copilot",
                "subtype": "stage",
                "details": {"stage_name": "main_01-07"},
            },
            {
                "type": "copilot",
                "subtype": "start",
            },
            {
                "type": "copilot",
                "subtype": "action",
                "details": {
                    "type": "Deploy",
                    "name": "棘刺",
                    "location": [6, 3],
                    "direction": "Left",
                },
            },
        ]

    def notes(self) -> list[str]:
        return [
            (
                "所有字段均支持运行中修改；主要用法是在运行中通过 run_update_params "
                "连续推送 subtype=action 的单步作战指令。"
            ),
            (
                "subtype=action 时，details 按 MCP_SPEC §7.2 动作白名单校验，"
                "非法动作返回 VALIDATION_REJECTED。"
            ),
        ]

    def new_parser(self) -> EventParser:
        return SingleStepEventParser()

    def summarize(
        self,
        parser_state: dict[str, Any],
        common: dict[str, Any],
    ) -> dict[str, Any]:
        raw_params = common.get("params")
        params: dict[str, Any] = raw_params if isinstance(raw_params, dict) else {}
        subtype = parser_state.get("subtype") or params.get("subtype")
        from_parser = int(parser_state.get("actions_pushed", 0))
        from_common = int(common.get("actions_pushed", 0) or 0)
        actions_pushed = max(from_parser, from_common)
        if (
            actions_pushed == 0
            and subtype == "action"
            and common.get("status") == "succeeded"
        ):
            actions_pushed = 1
        return {
            "subtype": str(subtype) if subtype is not None else None,
            "actions_pushed": actions_pushed,
        }


__all__ = [
    "SingleStepEventParser",
    "SingleStepTaskSpec",
]
