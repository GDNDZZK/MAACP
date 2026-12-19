# SPDX-License-Identifier: AGPL-3.0-only
"""ParadoxCopilot (悖论模拟自动抄作业) TaskSpec and EventParser.

Strictly aligned with MCP_SPEC.md §5.1–§5.3.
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

_SCHEMA_PATH = Path(__file__).resolve().parent / "schemas" / "ParadoxCopilot.json"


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


class ParadoxCopilotEventParser(EventParser):
    """Stateful event parser for `ParadoxCopilot` runs."""

    def __init__(self) -> None:
        self._items: list[dict[str, Any]] = []
        self._had_error: bool = False

    def _current_item(self) -> dict[str, Any]:
        if not self._items:
            self._items.append({"id": "", "filename": "", "loaded": False, "result": "unknown"})
        return self._items[-1]

    def feed(self, msg: int, details: dict[str, Any], ts: str) -> list[SemanticEvent]:
        events: list[SemanticEvent] = []

        if msg == AsstMsg.SubTaskStart:
            task_name, exec_times = _extract_process_task(details)
            if not task_name:
                return events
            if task_name in {"MissionCompletedFlag", "ParadoxMissionCompleted"}:
                self._current_item()["result"] = "win"
                events.append(
                    SemanticEvent(
                        kind="step",
                        text="ParadoxCopilot 战斗胜利",
                        data={"task": task_name, "exec_times": exec_times},
                        ts=ts,
                    )
                )
            elif task_name in {"MissionFailedFlag", "ParadoxMissionFailed"}:
                self._had_error = True
                self._current_item()["result"] = "fail"
                events.append(
                    SemanticEvent(
                        kind="step",
                        text="ParadoxCopilot 战斗失败",
                        data={"task": task_name, "exec_times": exec_times},
                        ts=ts,
                    )
                )
            return events

        if msg == AsstMsg.SubTaskExtraInfo:
            what = str(details.get("what") or "")
            extra = details.get("details")
            extra_dict = extra if isinstance(extra, dict) else {}

            if what == "CopilotListLoadTaskFileSuccess":
                item_id = str(extra_dict.get("id") or details.get("id") or "")
                filename = str(
                    extra_dict.get("filename")
                    or extra_dict.get("name")
                    or details.get("filename")
                    or ""
                )
                entry = {
                    "id": item_id,
                    "filename": filename,
                    "loaded": True,
                    "result": "unknown",
                }
                self._items.append(entry)
                events.append(
                    SemanticEvent(
                        kind="paradox_copilot.file_loaded",
                        text=f"悖论模拟加载作业：{item_id or filename}",
                        data={"id": item_id, "filename": filename},
                        ts=ts,
                    )
                )
            elif what == "StageInfo":
                stage_name = str(extra_dict.get("name") or extra_dict.get("stage_name") or "")
                if not self._items:
                    self._items.append(
                        {
                            "id": stage_name,
                            "filename": "",
                            "loaded": True,
                            "result": "unknown",
                        }
                    )
                events.append(
                    SemanticEvent(
                        kind="paradox_copilot.stage_info",
                        text=f"悖论模拟关卡：{stage_name}",
                        data={"stage_name": stage_name},
                        ts=ts,
                    )
                )
            elif what in {"StageInfoError", "UnsupportedLevel"}:
                self._had_error = True
                self._current_item()["result"] = "fail"
                events.append(
                    SemanticEvent(
                        kind=f"paradox_copilot.{what.lower()}",
                        text=f"悖论模拟异常：{what}",
                        data=dict(extra_dict),
                        ts=ts,
                    )
                )
            return events

        if msg in (AsstMsg.SubTaskError, AsstMsg.TaskChainError):
            self._had_error = True
            self._current_item()["result"] = "fail"
            return events

        if msg == AsstMsg.TaskChainCompleted:
            if not self._had_error:
                for item in self._items:
                    if item.get("result") == "unknown":
                        item["result"] = "win"
            return events

        return events

    def progress(self) -> dict[str, Any]:
        return {
            "items_loaded": sum(1 for item in self._items if item.get("loaded")),
            "items_won": sum(1 for item in self._items if item.get("result") == "win"),
        }

    def state(self) -> dict[str, Any]:
        return {"items": copy.deepcopy(self._items)}


class ParadoxCopilotTaskSpec(TaskSpec):
    """Specification for the `ParadoxCopilot` MaaCore task."""

    type: ClassVar[TaskType] = "ParadoxCopilot"
    title: ClassVar[str] = "悖论模拟自动抄作业"
    long_running: ClassVar[bool] = True
    summary_fields: ClassVar[tuple[str, ...]] = ("items",)

    def schema(self) -> dict[str, Any]:
        return copy.deepcopy(_load_schema())

    def examples(self) -> list[dict[str, Any]]:
        return [
            {"copilot_ref": "cop_prts_30001_deadbeef"},
            {
                "list": [
                    {"copilot_ref": "cop_prts_30001_deadbeef"},
                    {"id": "paradox-amiya", "copilot_ref": "cop_prts_30002_cafebabe"},
                ]
            },
        ]

    def notes(self) -> list[str]:
        return [
            "filename / copilot_ref / copilot_json / list 四选一。",
            (
                "list 元素使用 copilot_ref 时，若省略 id 则自动填入 prts 作业 ID"
                "（回退为 ref），透传至 CopilotListLoadTaskFileSuccess。"
            ),
        ]

    def prepare(self, params: dict[str, Any], ctx: PrepareContext) -> PreparedTask:
        validated = self.validate(params)
        warnings: list[WarningDict] = self.warnings(validated)
        temp_files: list[Path] = []
        paradox_items_meta: list[dict[str, Any]] = []

        ext_keys = set(self.maacp_extensions)
        core_params: dict[str, Any] = {
            k: copy.deepcopy(v) for k, v in validated.items() if k not in ext_keys
        }

        if "copilot_ref" in validated:
            ref_id = str(validated["copilot_ref"])
            out_path, res, meta = validate_and_materialize_copilot(
                ctx,
                kind="paradox",
                copilot_ref=ref_id,
                prefix="paradox",
            )
            temp_files.append(out_path)
            warnings.extend(res.warnings)
            resolved_id = str(meta.get("prts_id") or ref_id)
            paradox_items_meta.append({"id": resolved_id, "filename": str(out_path)})
            core_params["filename"] = str(out_path)
        elif "copilot_json" in validated:
            out_path, res, meta = validate_and_materialize_copilot(
                ctx,
                kind="paradox",
                copilot_json=validated["copilot_json"],
                prefix="paradox",
            )
            temp_files.append(out_path)
            warnings.extend(res.warnings)
            resolved_id = str(meta.get("stage_name") or out_path.stem)
            paradox_items_meta.append({"id": resolved_id, "filename": str(out_path)})
            core_params["filename"] = str(out_path)
        elif "filename" in validated:
            raw_fn = str(validated["filename"])
            out_path, res, meta = validate_and_materialize_copilot(
                ctx,
                kind="paradox",
                filename=raw_fn,
                prefix="paradox",
            )
            temp_files.append(out_path)
            warnings.extend(res.warnings)
            resolved_id = str(meta.get("stage_name") or Path(raw_fn).stem)
            paradox_items_meta.append({"id": resolved_id, "filename": str(out_path)})
            core_params["filename"] = str(out_path)
        elif "list" in validated:
            core_list: list[str | dict[str, Any]] = []
            for entry in validated["list"]:
                if isinstance(entry, str):
                    out_path, res, _meta = validate_and_materialize_copilot(
                        ctx,
                        kind="paradox",
                        filename=entry,
                        prefix="paradox",
                    )
                    temp_files.append(out_path)
                    warnings.extend(res.warnings)
                    paradox_items_meta.append(
                        {"id": Path(entry).stem, "filename": str(out_path)}
                    )
                    core_list.append(str(out_path))
                else:
                    if "copilot_ref" in entry:
                        ref_id = str(entry["copilot_ref"])
                        out_path, res, meta = validate_and_materialize_copilot(
                            ctx,
                            kind="paradox",
                            copilot_ref=ref_id,
                            prefix="paradox",
                        )
                        default_id = str(meta.get("prts_id") or ref_id)
                    else:
                        raw_fn = str(entry["filename"])
                        out_path, res, _meta = validate_and_materialize_copilot(
                            ctx,
                            kind="paradox",
                            filename=raw_fn,
                            prefix="paradox",
                        )
                        default_id = Path(raw_fn).stem

                    temp_files.append(out_path)
                    warnings.extend(res.warnings)
                    resolved_id = str(entry.get("id") or default_id)

                    core_entry = {
                        k: copy.deepcopy(v)
                        for k, v in entry.items()
                        if k not in {"copilot_ref", "filename"}
                    }
                    core_entry["id"] = resolved_id
                    core_entry["filename"] = str(out_path)
                    core_list.append(core_entry)
                    paradox_items_meta.append({"id": resolved_id, "filename": str(out_path)})
            core_params["list"] = core_list

        return PreparedTask(
            core_type=self.type,
            core_params=core_params,
            effective_params=validated,
            warnings=warnings,
            temp_files=temp_files,
            metadata={"paradox_items": paradox_items_meta},
        )

    def new_parser(self) -> EventParser:
        return ParadoxCopilotEventParser()

    def summarize(
        self,
        parser_state: dict[str, Any],
        common: dict[str, Any],
    ) -> dict[str, Any]:
        observed = list(parser_state.get("items", []))
        raw_meta = common.get("metadata")
        metadata: dict[str, Any] = raw_meta if isinstance(raw_meta, dict) else {}
        prepared_meta = metadata.get("paradox_items")
        meta_list = prepared_meta if isinstance(prepared_meta, list) else []
        if observed:
            items: list[dict[str, Any]] = []
            for idx, obs in enumerate(observed):
                fallback = (
                    meta_list[idx]
                    if idx < len(meta_list) and isinstance(meta_list[idx], dict)
                    else {}
                )
                items.append(
                    {
                        "id": str(obs.get("id") or fallback.get("id") or ""),
                        "filename": str(obs.get("filename") or fallback.get("filename") or ""),
                        "loaded": bool(obs.get("loaded", False)),
                        "result": str(obs.get("result", "unknown")),
                    }
                )
            # Append any planned items that were never reached
            for rem in meta_list[len(observed) :]:
                if isinstance(rem, dict):
                    items.append(
                        {
                            "id": str(rem.get("id") or ""),
                            "filename": str(rem.get("filename") or ""),
                            "loaded": False,
                            "result": "unknown",
                        }
                    )
            return {"items": items}

        return {
            "items": [
                {
                    "id": str(m.get("id") or ""),
                    "filename": str(m.get("filename") or ""),
                    "loaded": False,
                    "result": "unknown",
                }
                for m in meta_list
                if isinstance(m, dict)
            ]
        }


__all__ = [
    "ParadoxCopilotEventParser",
    "ParadoxCopilotTaskSpec",
]
