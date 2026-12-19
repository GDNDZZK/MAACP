# SPDX-License-Identifier: AGPL-3.0-only
"""Infrast task specification, custom schedule preparation, parser, and summary (MCP_SPEC.md §5)."""

from __future__ import annotations

import copy
import json
from collections.abc import Mapping
from functools import lru_cache
from pathlib import Path
from typing import Any, ClassVar

from maacp.core.enums import AsstMsg
from maacp.errors import ErrorCode, MaacpError, WarningDict
from maacp.infra.validate import validate_infra
from maacp.runs.events import extract_process_task_info
from maacp.tasks.base import (
    EventParser,
    PrepareContext,
    PreparedTask,
    SemanticEvent,
    TaskSpec,
    TaskType,
)
from maacp.tasks.key_tasks import INFRAST_KEY_TASKS, matches_any_prefix
from maacp.util.atomic import atomic_write_json
from maacp.util.ulid import new_prefixed_id

KEY_TASKS: dict[str, tuple[str, ...]] = dict(INFRAST_KEY_TASKS)
_SCHEMA_PATH = Path(__file__).resolve().parent / "schemas" / "Infrast.json"


@lru_cache(maxsize=1)
def _load_schema() -> dict[str, Any]:
    return json.loads(_SCHEMA_PATH.read_text(encoding="utf-8"))


def _to_int(val: Any, default: int = 0) -> int:
    if isinstance(val, bool):
        return default
    if isinstance(val, int):
        return val
    if isinstance(val, float):
        return int(val)
    if isinstance(val, str) and val.strip().lstrip("-").isdigit():
        return int(val.strip())
    return default


class InfrastEventParser(EventParser):
    """Stateful parser for `Infrast` facility/product/staff/custom-schedule callbacks."""

    def __init__(self) -> None:
        self._facilities: list[dict[str, Any]] = []
        self._fac_by_key: dict[tuple[str, int], dict[str, Any]] = {}
        self._current_fac: dict[str, Any] | None = None
        self._dorm_double_confirms: int = 0
        self.handled_last_extra: bool = False

    def _get_or_create_facility(self, facility: str, index: int) -> dict[str, Any]:
        key = (facility, index)
        entry = self._fac_by_key.get(key)
        if entry is None:
            entry = {
                "facility": facility,
                "index": index,
                "product": None,
                "not_enough_staff": False,
                "kept_unchanged_reason": None,
                "custom_issues": [],
            }
            self._fac_by_key[key] = entry
            self._facilities.append(entry)
        self._current_fac = entry
        return entry

    def feed(self, msg: int, details: dict[str, Any], ts: str) -> list[SemanticEvent]:
        self.handled_last_extra = False

        if msg == int(AsstMsg.SubTaskStart):
            task_name, _ = extract_process_task_info(details)
            if task_name and matches_any_prefix(task_name, KEY_TASKS["dorm_double_confirm"]):
                self._dorm_double_confirms += 1
            return []

        if msg != int(AsstMsg.SubTaskExtraInfo):
            return []

        what = str(details.get("what") or "")
        inner = details.get("details")
        inner_dict = inner if isinstance(inner, Mapping) else {}

        if what == "EnterFacility":
            self.handled_last_extra = True
            facility = str(inner_dict.get("facility") or "")
            index = _to_int(inner_dict.get("index"), default=0)
            entry = self._get_or_create_facility(facility, index)
            return [
                SemanticEvent(
                    kind="infrast.enter_facility",
                    text=f"进入设施：{facility} #{index}",
                    data={"facility": entry["facility"], "index": entry["index"]},
                    ts=ts,
                )
            ]

        if what == "ProductOfFacility":
            self.handled_last_extra = True
            facility = str(
                inner_dict.get("facility")
                or (self._current_fac["facility"] if self._current_fac else "")
            )
            index = _to_int(
                inner_dict.get("index"),
                default=self._current_fac["index"] if self._current_fac else 0,
            )
            product = str(inner_dict.get("product") or "")
            entry = self._get_or_create_facility(facility, index)
            entry["product"] = product or None
            return [
                SemanticEvent(
                    kind="infrast.product",
                    text=f"设施产物：{facility} #{index} -> {product}",
                    data={
                        "facility": entry["facility"],
                        "index": entry["index"],
                        "product": entry["product"],
                    },
                    ts=ts,
                )
            ]

        if what == "NotEnoughStaff":
            self.handled_last_extra = True
            facility = str(
                inner_dict.get("facility")
                or (self._current_fac["facility"] if self._current_fac else "")
            )
            index = _to_int(
                inner_dict.get("index"),
                default=self._current_fac["index"] if self._current_fac else 0,
            )
            entry = self._get_or_create_facility(facility, index)
            entry["not_enough_staff"] = True
            return [
                SemanticEvent(
                    kind="infrast.not_enough_staff",
                    text=f"设施干员不足：{facility} #{index}",
                    data={"facility": entry["facility"], "index": entry["index"]},
                    ts=ts,
                )
            ]

        if what.startswith("CustomInfrast"):
            self.handled_last_extra = True
            facility = str(
                inner_dict.get("facility")
                or (self._current_fac["facility"] if self._current_fac else "")
            )
            index = _to_int(
                inner_dict.get("index"),
                default=self._current_fac["index"] if self._current_fac else 0,
            )
            entry = self._get_or_create_facility(facility, index)
            reason = str(
                inner_dict.get("reason")
                or inner_dict.get("why")
                or inner_dict.get("message")
                or what
            )
            if "Unchanged" in what or "Skip" in what or inner_dict.get("kept_unchanged"):
                entry["kept_unchanged_reason"] = reason
            else:
                issue: dict[str, Any] = {"what": what, "message": reason}
                if "operator" in inner_dict:
                    issue["operator"] = inner_dict["operator"]
                entry["custom_issues"].append(issue)
            return [
                SemanticEvent(
                    kind="infrast.custom",
                    text=f"自定义排班提示（{facility} #{index}）：{reason}",
                    data={
                        "what": what,
                        "facility": entry["facility"],
                        "index": entry["index"],
                        "reason": reason,
                    },
                    ts=ts,
                )
            ]

        return []

    def progress(self) -> dict[str, Any]:
        return {
            "facilities_visited": len(self._facilities),
            "dorm_double_confirms": self._dorm_double_confirms,
        }

    def state(self) -> dict[str, Any]:
        return {
            "facilities": copy.deepcopy(self._facilities),
            "dorm_double_confirms": self._dorm_double_confirms,
        }


class InfrastTaskSpec(TaskSpec):
    """`Infrast`（基建换班）TaskSpec."""

    type: ClassVar[TaskType] = "Infrast"
    title: ClassVar[str] = "基建换班"
    long_running: ClassVar[bool] = False
    summary_fields: ClassVar[tuple[str, ...]] = (
        "facilities",
        "dorm_double_confirms",
        "plan_index",
    )

    def schema(self) -> dict[str, Any]:
        return copy.deepcopy(_load_schema())

    def examples(self) -> list[dict[str, Any]]:
        return [
            {
                "mode": 0,
                "facility": ["Mfg", "Trade", "Power", "Control", "Reception", "Office", "Dorm"],
                "drones": "Money",
                "threshold": 0.3,
            },
            {
                "mode": 10000,
                "facility": ["Mfg", "Trade", "Power", "Control", "Dorm"],
                "infra_ref": "infra_01JEXAMPLE",
                "plan_index": 0,
            },
        ]

    def prepare(self, params: dict[str, Any], ctx: PrepareContext) -> PreparedTask:
        validated = self.validate(params)
        all_warnings: list[WarningDict] = list(self.warnings(validated))

        ext_keys = set(self.maacp_extensions)
        core_params = {k: v for k, v in validated.items() if k not in ext_keys}
        temp_files: list[Path] = []

        infra_ref = validated.get("infra_ref")
        infra_json = validated.get("infra_json")
        filename = validated.get("filename")
        plan_index = validated.get("plan_index")

        if infra_ref is not None or infra_json is not None:
            validation = validate_infra(
                json_data=infra_json if infra_json is not None else None,
                infra_ref=infra_ref if infra_ref is not None else None,
                plan_index=plan_index if isinstance(plan_index, int) else None,
                refs=ctx.refs,
                paths=ctx.paths,
                register_ref=False,
            )
            all_warnings.extend(validation.get("warnings", []))
            if not validation.get("valid", False):
                raise MaacpError(
                    ErrorCode.SCHEMA_INVALID,
                    "Custom infrastructure schedule failed validation",
                    details={"task_type": self.type, "errors": validation.get("errors", [])},
                    hint="请先使用 infra_validate 修正排班 JSON 中的错误",
                )

            schedule_payload: Any
            if infra_ref is not None:
                _, schedule_payload = ctx.refs.get(infra_ref)
            else:
                schedule_payload = infra_json

            temp_path = ctx.files_dir / f"{new_prefixed_id('infra_sched')}.json"
            atomic_write_json(temp_path, schedule_payload)
            core_params["filename"] = str(temp_path)
            temp_files.append(temp_path)
        elif filename is not None and validated.get("mode") == 10000:
            validation = validate_infra(
                path=str(filename),
                plan_index=plan_index if isinstance(plan_index, int) else None,
                paths=ctx.paths,
                register_ref=False,
            )
            all_warnings.extend(validation.get("warnings", []))
            if not validation.get("valid", False):
                raise MaacpError(
                    ErrorCode.SCHEMA_INVALID,
                    f"Custom infrastructure schedule file failed validation: {filename}",
                    details={"task_type": self.type, "errors": validation.get("errors", [])},
                )

        return PreparedTask(
            core_type=self.type,
            core_params=core_params,
            effective_params=validated,
            warnings=all_warnings,
            temp_files=temp_files,
            metadata={"plan_index": plan_index},
        )

    def new_parser(self) -> EventParser:
        return InfrastEventParser()

    def summarize(
        self,
        parser_state: dict[str, Any],
        common: dict[str, Any],
    ) -> dict[str, Any]:
        raw_params = common.get("params")
        params: dict[str, Any] = raw_params if isinstance(raw_params, dict) else {}
        raw_counts = common.get("process_counts")
        process_counts: dict[str, Any] = raw_counts if isinstance(raw_counts, dict) else {}
        dorm_confirms = max(
            int(parser_state.get("dorm_double_confirms", 0)),
            int(process_counts.get("InfrastDormDoubleConfirmButton", 0)),
        )
        plan_index = params.get("plan_index")
        return {
            "facilities": copy.deepcopy(parser_state.get("facilities", [])),
            "dorm_double_confirms": dorm_confirms,
            "plan_index": plan_index if isinstance(plan_index, int) else None,
        }


__all__ = ["KEY_TASKS", "InfrastEventParser", "InfrastTaskSpec"]
