# SPDX-License-Identifier: AGPL-3.0-only
"""Copilot (自动抄作业) TaskSpec, EventParser, and shared copilot prepare helpers.

Strictly aligned with MCP_SPEC.md §5.1–§5.3 and §7.1–§7.3.
"""

from __future__ import annotations

import asyncio
import copy
import json
import re
from collections.abc import Coroutine
from concurrent.futures import ThreadPoolExecutor
from functools import lru_cache
from pathlib import Path
from typing import Any, ClassVar, TypeVar

from maacp.copilot.validate import CopilotValidationResult, CopilotValidator
from maacp.core.enums import AsstMsg
from maacp.errors import MaacpError, WarningDict
from maacp.tasks.base import (
    EventParser,
    PrepareContext,
    PreparedTask,
    SemanticEvent,
    TaskSpec,
    TaskType,
)
from maacp.util.atomic import atomic_write_json
from maacp.util.ulid import new_ulid

_SCHEMA_PATH = Path(__file__).resolve().parent / "schemas" / "Copilot.json"
_PRTS_REF_RE = re.compile(r"^cop_prts_(\d+)_")

_T = TypeVar("_T")


@lru_cache(maxsize=1)
def _load_schema() -> dict[str, Any]:
    return json.loads(_SCHEMA_PATH.read_text(encoding="utf-8"))


def run_coro_sync(coro: Coroutine[Any, Any, _T]) -> _T:
    """Execute an async coroutine safely from synchronous `TaskSpec.prepare()`."""
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        return asyncio.run(coro)
    with ThreadPoolExecutor(max_workers=1) as executor:
        return executor.submit(asyncio.run, coro).result()


def build_copilot_validator(ctx: PrepareContext) -> CopilotValidator:
    """Construct a `CopilotValidator` using `PrepareContext` (offline-safe in `prepare()`)."""
    module_table = None
    battle_data = None
    svc = getattr(ctx.services, "copilot", None) if ctx.services is not None else None
    if isinstance(svc, CopilotValidator):
        module_table = getattr(svc, "_fixed_module_table", None)
        battle_data = getattr(svc, "_battle_data", None)
    return CopilotValidator(
        refs=ctx.refs,
        paths=ctx.paths,
        module_table=module_table,
        battle_data=battle_data,
        core_version=ctx.core_version,
        allow_network=False,
    )


def inspect_copilot_ref_metadata(refs: Any, copilot_ref: str) -> dict[str, Any]:
    """Extract optional `prts_id` and `attribution` metadata from a `RefStore` copilot entry."""
    meta: dict[str, Any] = {"copilot_ref": copilot_ref}
    m = _PRTS_REF_RE.match(copilot_ref)
    if m:
        meta["prts_id"] = int(m.group(1))

    if refs is None:
        return meta
    try:
        record, payload = refs.get(copilot_ref)
    except MaacpError:
        return meta

    rec_meta = getattr(record, "meta", None)
    if isinstance(rec_meta, dict):
        if "prts_id" in rec_meta and rec_meta["prts_id"] is not None:
            meta["prts_id"] = rec_meta["prts_id"]
        elif "id" in rec_meta and rec_meta["id"] is not None:
            meta["prts_id"] = rec_meta["id"]
        if isinstance(rec_meta.get("attribution"), dict):
            meta["attribution"] = dict(rec_meta["attribution"])

    if isinstance(payload, dict):
        if "prts_id" not in meta and payload.get("prts_id") is not None:
            meta["prts_id"] = payload["prts_id"]
        if "attribution" not in meta and isinstance(payload.get("attribution"), dict):
            meta["attribution"] = dict(payload["attribution"])

    return meta


def validate_and_materialize_copilot(
    ctx: PrepareContext,
    *,
    kind: str,
    copilot_ref: str | None = None,
    copilot_json: dict[str, Any] | str | None = None,
    filename: str | None = None,
    prefix: str = "copilot",
) -> tuple[Path, CopilotValidationResult, dict[str, Any]]:
    """Run W7 pure-whitelist validation + v2->v3 migration and write cleaned JSON to temp file.

    Raises `MaacpError(VALIDATION_REJECTED)` on invalid copilot content,
    `MaacpError(REF_NOT_FOUND)` on missing ref, or `MaacpError(SCHEMA_INVALID)` on missing file.
    """
    validator = build_copilot_validator(ctx)
    result = run_coro_sync(
        validator.validate_and_require(
            copilot_ref=copilot_ref,
            json_data=copilot_json,
            path=filename,
            kind=kind,
            register_ref=False,
        )
    )
    assert result.cleaned is not None

    ctx.files_dir.mkdir(parents=True, exist_ok=True)
    out_path = ctx.files_dir / f"{prefix}_{new_ulid()}.json"
    atomic_write_json(out_path, result.cleaned, indent=2)

    item_meta: dict[str, Any] = {}
    if copilot_ref is not None:
        item_meta.update(inspect_copilot_ref_metadata(ctx.refs, copilot_ref))
    if result.stage_name is not None:
        item_meta["stage_name"] = result.stage_name
    if result.migrated_from is not None:
        item_meta["migrated_from"] = result.migrated_from
    item_meta["filename"] = str(out_path)
    return out_path, result, item_meta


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


class CopilotEventParser(EventParser):
    """Stateful event parser for `Copilot` runs."""

    def __init__(self) -> None:
        self._items: list[dict[str, Any]] = []
        self._loops_done: int = 0
        self._missing_opers: list[str] = []
        self._failed_screenshot: str | None = None
        self._had_error: bool = False

    def _current_item(self) -> dict[str, Any]:
        if not self._items:
            self._items.append({"stage_name": "", "result": "unknown"})
        return self._items[-1]

    def _start_or_update_stage(
        self,
        stage_name: str,
        map_size: list[int] | None = None,
    ) -> dict[str, Any]:
        if self._items and self._items[-1].get("result") == "unknown" and not self._items[-1].get(
            "stage_name"
        ):
            item = self._items[-1]
            item["stage_name"] = stage_name
        elif (
            self._items
            and self._items[-1].get("stage_name") == stage_name
            and self._items[-1].get("result") == "unknown"
        ):
            item = self._items[-1]
        else:
            item: dict[str, Any] = {"stage_name": stage_name, "result": "unknown"}
            self._items.append(item)
        if map_size is not None:
            item["map_size"] = map_size
        return item

    def feed(self, msg: int, details: dict[str, Any], ts: str) -> list[SemanticEvent]:
        events: list[SemanticEvent] = []

        if msg == AsstMsg.SubTaskStart:
            task_name, exec_times = _extract_process_task(details)
            if not task_name:
                return events
            if task_name in {"MissionCompletedFlag", "CopilotMissionCompleted"}:
                self._loops_done += 1
                self._current_item()["result"] = "win"
                events.append(
                    SemanticEvent(
                        kind="step",
                        text=f"Copilot 战斗胜利（第 {self._loops_done} 次）",
                        data={"task": task_name, "exec_times": exec_times},
                        ts=ts,
                    )
                )
            elif task_name in {"MissionFailedFlag", "CopilotMissionFailed"}:
                self._had_error = True
                self._current_item()["result"] = "fail"
                events.append(
                    SemanticEvent(
                        kind="step",
                        text="Copilot 战斗失败",
                        data={"task": task_name, "exec_times": exec_times},
                        ts=ts,
                    )
                )
            elif task_name in {"StartButton2", "BattleStart", "CopilotStart"}:
                events.append(
                    SemanticEvent(
                        kind="step",
                        text=f"Copilot: {task_name}",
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
                map_size: list[int] | None = None
                raw_size = extra_dict.get("map_size")
                if isinstance(raw_size, list) and len(raw_size) == 2:
                    map_size = [int(raw_size[0]), int(raw_size[1])]
                elif "width" in extra_dict and "height" in extra_dict:
                    map_size = [int(extra_dict["width"]), int(extra_dict["height"])]
                self._start_or_update_stage(stage_name, map_size=map_size)
                events.append(
                    SemanticEvent(
                        kind="copilot.stage_info",
                        text=f"加载关卡：{stage_name}",
                        data={"stage_name": stage_name, "map_size": map_size},
                        ts=ts,
                    )
                )
            elif what == "StageInfoError":
                self._had_error = True
                stage_name = str(
                    extra_dict.get("name") or extra_dict.get("stage_name") or ""
                )
                item = (
                    self._start_or_update_stage(stage_name)
                    if stage_name
                    else self._current_item()
                )
                item["result"] = "fail"
                events.append(
                    SemanticEvent(
                        kind="copilot.stage_info_error",
                        text=f"关卡信息错误：{stage_name or 'unknown'}",
                        data=dict(extra_dict),
                        ts=ts,
                    )
                )
            elif what == "UnsupportedLevel":
                self._had_error = True
                stage_name = str(
                    extra_dict.get("name")
                    or extra_dict.get("stage_name")
                    or extra_dict.get("level")
                    or ""
                )
                item = (
                    self._start_or_update_stage(stage_name)
                    if stage_name
                    else self._current_item()
                )
                item["unsupported_level"] = True
                item["result"] = "fail"
                events.append(
                    SemanticEvent(
                        kind="copilot.unsupported_level",
                        text=f"不支持的关卡：{stage_name or 'unknown'}",
                        data=dict(extra_dict),
                        ts=ts,
                    )
                )
            elif what in {"CopilotPrecheckFile", "CopilotFormation"}:
                missing = extra_dict.get("missing_opers") or extra_dict.get("missing")
                if isinstance(missing, list):
                    for op in missing:
                        op_str = str(op)
                        if op_str and op_str not in self._missing_opers:
                            self._missing_opers.append(op_str)
                events.append(
                    SemanticEvent(
                        kind="copilot.precheck",
                        text="作业预检信息",
                        data=dict(extra_dict),
                        ts=ts,
                    )
                )
            return events

        if msg in (AsstMsg.SubTaskError, AsstMsg.TaskChainError):
            self._had_error = True
            if self._items and self._items[-1].get("result") == "unknown":
                self._items[-1]["result"] = "fail"
            elif not self._items:
                self._items.append({"stage_name": "", "result": "fail"})
            return events

        if msg == AsstMsg.TaskChainCompleted:
            if not self._had_error:
                for item in self._items:
                    if item.get("result") == "unknown":
                        item["result"] = "win"
                if self._loops_done == 0 and self._items:
                    self._loops_done = sum(1 for it in self._items if it.get("result") == "win")
            return events

        return events

    def progress(self) -> dict[str, Any]:
        return {
            "loops_done": self._loops_done,
            "items_seen": len(self._items),
        }

    def state(self) -> dict[str, Any]:
        return {
            "items": copy.deepcopy(self._items),
            "loops_done": self._loops_done,
            "missing_opers": list(self._missing_opers),
            "failed_screenshot": self._failed_screenshot,
        }


class CopilotTaskSpec(TaskSpec):
    """Specification for the `Copilot` MaaCore task."""

    type: ClassVar[TaskType] = "Copilot"
    title: ClassVar[str] = "自动抄作业"
    long_running: ClassVar[bool] = True
    summary_fields: ClassVar[tuple[str, ...]] = (
        "items",
        "loops_done",
        "formation",
        "failed_screenshot",
    )

    def schema(self) -> dict[str, Any]:
        return copy.deepcopy(_load_schema())

    def examples(self) -> list[dict[str, Any]]:
        return [
            {
                "copilot_ref": "cop_prts_20304_abcdef12",
                "formation": True,
                "loop_times": 1,
                "support_unit_usage": 1,
            },
            {
                "copilot_list": [
                    {"copilot_ref": "cop_prts_20304_abcdef12"},
                    {"copilot_ref": "cop_prts_20305_12345678", "is_raid": True},
                ]
            },
        ]

    def notes(self) -> list[str]:
        return [
            "filename / copilot_ref / copilot_json / copilot_list 四选一。",
            (
                "所有作业输入（包括直接传 filename）都会在 prepare 阶段执行纯白名单校验"
                "与 v2->v3 迁移，不通过返回 VALIDATION_REJECTED。"
            ),
        ]

    def prepare(self, params: dict[str, Any], ctx: PrepareContext) -> PreparedTask:
        validated = self.validate(params)
        warnings: list[WarningDict] = self.warnings(validated)
        temp_files: list[Path] = []
        copilot_items_meta: list[dict[str, Any]] = []

        ext_keys = set(self.maacp_extensions)
        core_params: dict[str, Any] = {
            k: copy.deepcopy(v) for k, v in validated.items() if k not in ext_keys
        }

        if "copilot_ref" in validated:
            out_path, res, meta = validate_and_materialize_copilot(
                ctx,
                kind="copilot",
                copilot_ref=str(validated["copilot_ref"]),
                prefix="copilot",
            )
            temp_files.append(out_path)
            warnings.extend(res.warnings)
            copilot_items_meta.append(meta)
            core_params["filename"] = str(out_path)
        elif "copilot_json" in validated:
            out_path, res, meta = validate_and_materialize_copilot(
                ctx,
                kind="copilot",
                copilot_json=validated["copilot_json"],
                prefix="copilot",
            )
            temp_files.append(out_path)
            warnings.extend(res.warnings)
            copilot_items_meta.append(meta)
            core_params["filename"] = str(out_path)
        elif "filename" in validated:
            out_path, res, meta = validate_and_materialize_copilot(
                ctx,
                kind="copilot",
                filename=str(validated["filename"]),
                prefix="copilot",
            )
            temp_files.append(out_path)
            warnings.extend(res.warnings)
            copilot_items_meta.append(meta)
            core_params["filename"] = str(out_path)
        elif "copilot_list" in validated:
            core_list: list[dict[str, Any]] = []
            for entry in validated["copilot_list"]:
                if "copilot_ref" in entry:
                    out_path, res, meta = validate_and_materialize_copilot(
                        ctx,
                        kind="copilot",
                        copilot_ref=str(entry["copilot_ref"]),
                        prefix="copilot",
                    )
                else:
                    out_path, res, meta = validate_and_materialize_copilot(
                        ctx,
                        kind="copilot",
                        filename=str(entry["filename"]),
                        prefix="copilot",
                    )
                temp_files.append(out_path)
                warnings.extend(res.warnings)
                copilot_items_meta.append(meta)

                core_entry = {
                    k: copy.deepcopy(v)
                    for k, v in entry.items()
                    if k not in {"copilot_ref", "filename"}
                }
                core_entry["filename"] = str(out_path)
                core_list.append(core_entry)
            core_params["copilot_list"] = core_list

        return PreparedTask(
            core_type=self.type,
            core_params=core_params,
            effective_params=validated,
            warnings=warnings,
            temp_files=temp_files,
            metadata={"copilot_items": copilot_items_meta},
        )

    def new_parser(self) -> EventParser:
        return CopilotEventParser()

    def summarize(
        self,
        parser_state: dict[str, Any],
        common: dict[str, Any],
    ) -> dict[str, Any]:
        raw_items = list(parser_state.get("items", []))
        raw_meta = common.get("metadata")
        metadata: dict[str, Any] = raw_meta if isinstance(raw_meta, dict) else {}
        prepared_meta = metadata.get("copilot_items")
        meta_list = prepared_meta if isinstance(prepared_meta, list) else []

        merged_items: list[dict[str, Any]] = []
        count = max(len(raw_items), len(meta_list))
        for idx in range(count):
            obs: dict[str, Any] = (
                dict(raw_items[idx])
                if idx < len(raw_items)
                else {"stage_name": "", "result": "unknown"}
            )
            meta: dict[str, Any] = (
                meta_list[idx]
                if idx < len(meta_list) and isinstance(meta_list[idx], dict)
                else {}
            )
            entry: dict[str, Any] = {}
            if meta.get("copilot_ref") is not None:
                entry["copilot_ref"] = meta["copilot_ref"]
            if meta.get("prts_id") is not None:
                entry["prts_id"] = meta["prts_id"]
            if meta.get("attribution") is not None:
                entry["attribution"] = meta["attribution"]
            stage_name = obs.get("stage_name") or meta.get("stage_name") or ""
            entry["stage_name"] = str(stage_name)
            if obs.get("map_size") is not None:
                entry["map_size"] = obs["map_size"]
            entry["result"] = str(obs.get("result", "unknown"))
            if obs.get("unsupported_level"):
                entry["unsupported_level"] = True
            merged_items.append(entry)

        missing_opers = list(parser_state.get("missing_opers", []))
        formation: dict[str, Any] = {}
        if missing_opers:
            formation["missing_opers"] = missing_opers

        summary: dict[str, Any] = {
            "items": merged_items,
            "loops_done": int(parser_state.get("loops_done", 0)),
            "formation": formation,
        }

        failed_ss = parser_state.get("failed_screenshot")
        if failed_ss is None and common.get("status") == "failed":
            screenshots = common.get("screenshots")
            if isinstance(screenshots, list) and screenshots:
                failed_ss = str(screenshots[-1])
        if failed_ss is not None:
            summary["failed_screenshot"] = failed_ss

        return summary


__all__ = [
    "CopilotEventParser",
    "CopilotTaskSpec",
    "build_copilot_validator",
    "inspect_copilot_ref_metadata",
    "run_coro_sync",
    "validate_and_materialize_copilot",
]
