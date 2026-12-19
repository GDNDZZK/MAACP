# SPDX-License-Identifier: AGPL-3.0-only
"""Recruit task specification, event parser, Box overlay, and summary builder (MCP_SPEC.md §5)."""

from __future__ import annotations

import copy
import json
from collections.abc import Mapping
from functools import lru_cache
from pathlib import Path
from typing import Any, ClassVar

from maacp.box.overlay import overlay_recruit
from maacp.box.store import BoxStore
from maacp.core.enums import AsstMsg
from maacp.errors import ErrorCode, MaacpError
from maacp.runs.events import extract_process_task_info
from maacp.tasks.base import (
    EventParser,
    PrepareContext,
    PreparedTask,
    SemanticEvent,
    TaskSpec,
    TaskType,
)
from maacp.tasks.key_tasks import RECRUIT_KEY_TASKS, matches_any_prefix

KEY_TASKS: dict[str, tuple[str, ...]] = dict(RECRUIT_KEY_TASKS)
_SCHEMA_PATH = Path(__file__).resolve().parent / "schemas" / "Recruit.json"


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


def _new_slot(index: int) -> dict[str, Any]:
    return {
        "index": index,
        "tags": [],
        "level": 0,
        "combos": [],
        "selected_tags": [],
        "special_tags": [],
        "preserved_tag": None,
        "refreshed": 0,
        "confirmed": False,
        "expedited": False,
        "skipped_reason": None,
    }


def _normalize_combos(raw_result: Any) -> list[dict[str, Any]]:
    if not isinstance(raw_result, list):
        return []
    combos: list[dict[str, Any]] = []
    for item in raw_result:
        if not isinstance(item, Mapping):
            continue
        raw_tags = item.get("tags")
        tags = [str(t) for t in raw_tags] if isinstance(raw_tags, list) else []
        level = _to_int(item.get("level"), default=0)
        raw_opers = item.get("opers")
        opers: list[dict[str, Any]] = []
        if isinstance(raw_opers, list):
            for op in raw_opers:
                if not isinstance(op, Mapping):
                    continue
                op_entry: dict[str, Any] = {
                    "id": str(op.get("id") or op.get("char_id") or "").strip(),
                    "name": str(op.get("name") or "").strip(),
                    "level": _to_int(op.get("level"), default=level),
                }
                if "box" in op:
                    op_entry["box"] = op["box"]
                opers.append(op_entry)
        combos.append({"tags": tags, "level": level, "opers": opers})
    return combos


class RecruitEventParser(EventParser):
    """Stateful parser for `Recruit` callbacks across multiple recruitment slots."""

    def __init__(self) -> None:
        self._slots: list[dict[str, Any]] = []
        self._just_refreshed: bool = False
        self._permits_left: int | None = None
        self._box_ref: str | None = None
        self.handled_last_extra: bool = False

    def _ensure_current_slot(self) -> dict[str, Any]:
        if not self._slots:
            self._slots.append(_new_slot(0))
        return self._slots[-1]

    def _slot_for_detected_tags(self) -> dict[str, Any]:
        if not self._slots:
            slot = _new_slot(0)
            self._slots.append(slot)
            return slot
        current = self._slots[-1]
        if self._just_refreshed:
            self._just_refreshed = False
            return current
        if (
            current["confirmed"]
            or current["skipped_reason"] is not None
            or current["selected_tags"]
            or current["tags"]
        ):
            slot = _new_slot(len(self._slots))
            self._slots.append(slot)
            return slot
        return current

    def feed(self, msg: int, details: dict[str, Any], ts: str) -> list[SemanticEvent]:
        self.handled_last_extra = False

        if msg == int(AsstMsg.SubTaskStart):
            task_name, _ = extract_process_task_info(details)
            if task_name:
                if matches_any_prefix(task_name, KEY_TASKS["recruit_confirm"]):
                    slot = self._ensure_current_slot()
                    slot["confirmed"] = True
                elif matches_any_prefix(task_name, KEY_TASKS["recruit_now_confirm"]):
                    slot = self._ensure_current_slot()
                    slot["expedited"] = True
            return []

        if msg != int(AsstMsg.SubTaskExtraInfo):
            return []

        what = str(details.get("what") or "")
        inner = details.get("details")
        inner_dict = inner if isinstance(inner, Mapping) else {}

        if what == "RecruitTagsDetected":
            self.handled_last_extra = True
            raw_tags = inner_dict.get("tags")
            tags = [str(t) for t in raw_tags] if isinstance(raw_tags, list) else []
            slot = self._slot_for_detected_tags()
            slot["tags"] = tags
            return [
                SemanticEvent(
                    kind="recruit.tags",
                    text=f"公招槽位 #{slot['index']} 识别词条：{', '.join(tags)}",
                    data={"index": slot["index"], "tags": tags},
                    ts=ts,
                )
            ]

        if what == "RecruitResult":
            self.handled_last_extra = True
            slot = self._ensure_current_slot()
            raw_tags = inner_dict.get("tags")
            if isinstance(raw_tags, list) and not slot["tags"]:
                slot["tags"] = [str(t) for t in raw_tags]
            level = _to_int(inner_dict.get("level"), default=slot["level"])
            slot["level"] = level
            combos = _normalize_combos(inner_dict.get("result"))
            slot["combos"] = combos
            return [
                SemanticEvent(
                    kind="recruit.result",
                    text=f"公招槽位 #{slot['index']} 最高 {level}★（{len(combos)} 组组合）",
                    data={"index": slot["index"], "level": level, "combos": combos},
                    ts=ts,
                )
            ]

        if what == "RecruitTagsSelected":
            self.handled_last_extra = True
            slot = self._ensure_current_slot()
            raw_sel = inner_dict.get("tags")
            selected = [str(t) for t in raw_sel] if isinstance(raw_sel, list) else []
            slot["selected_tags"] = selected
            return [
                SemanticEvent(
                    kind="recruit.selected",
                    text=f"公招槽位 #{slot['index']} 选中词条：{', '.join(selected)}",
                    data={"index": slot["index"], "selected_tags": selected},
                    ts=ts,
                )
            ]

        if what == "RecruitTagsRefreshed":
            self.handled_last_extra = True
            slot = self._ensure_current_slot()
            slot["refreshed"] = int(slot["refreshed"]) + 1
            self._just_refreshed = True
            return [
                SemanticEvent(
                    kind="recruit.refreshed",
                    text=f"公招槽位 #{slot['index']} 刷新词条（第 {slot['refreshed']} 次）",
                    data={
                        "index": slot["index"],
                        "refreshed": slot["refreshed"],
                        "count": inner_dict.get("count"),
                        "refresh_empty": bool(inner_dict.get("refresh_empty", False)),
                    },
                    ts=ts,
                )
            ]

        if what == "RecruitSpecialTag":
            self.handled_last_extra = True
            slot = self._ensure_current_slot()
            added: list[str] = []
            if isinstance(inner_dict.get("tag"), str) and inner_dict["tag"]:
                added.append(inner_dict["tag"])
            elif isinstance(inner_dict.get("tags"), list):
                added.extend(str(t) for t in inner_dict["tags"] if t)
            for tag in added:
                if tag not in slot["special_tags"]:
                    slot["special_tags"].append(tag)
            return [
                SemanticEvent(
                    kind="recruit.special_tag",
                    text=f"公招槽位 #{slot['index']} 发现稀有词条：{', '.join(added)}",
                    data={"index": slot["index"], "special_tags": added},
                    ts=ts,
                )
            ]

        if what == "RecruitPreservedTag":
            self.handled_last_extra = True
            slot = self._ensure_current_slot()
            tag = str(inner_dict.get("tag") or "")
            slot["preserved_tag"] = tag or None
            if slot["skipped_reason"] is None:
                slot["skipped_reason"] = "preserved_tag"
            return [
                SemanticEvent(
                    kind="recruit.preserved_tag",
                    text=f"公招槽位 #{slot['index']} 保留词条：{tag}",
                    data={"index": slot["index"], "tag": tag},
                    ts=ts,
                )
            ]

        if what == "RecruitPermitReserved":
            self.handled_last_extra = True
            slot = self._ensure_current_slot()
            permits = inner_dict.get("permits", inner_dict.get("count"))
            if isinstance(permits, int) and not isinstance(permits, bool):
                self._permits_left = permits
            slot["skipped_reason"] = "permit_reserved"
            return [
                SemanticEvent(
                    kind="recruit.permit_reserved",
                    text=f"公招槽位 #{slot['index']} 触发许可保留阈值（剩余 {self._permits_left}）",
                    data={"index": slot["index"], "permits_left": self._permits_left},
                    ts=ts,
                )
            ]

        if what == "RecruitNoPermit":
            self.handled_last_extra = True
            slot = self._ensure_current_slot()
            self._permits_left = 0
            slot["skipped_reason"] = "no_permit"
            return [
                SemanticEvent(
                    kind="recruit.no_permit",
                    text=f"公招槽位 #{slot['index']} 招聘许可不足",
                    data={"index": slot["index"], "permits_left": 0},
                    ts=ts,
                )
            ]

        if what == "RecruitError":
            self.handled_last_extra = True
            slot = self._ensure_current_slot()
            why = str(inner_dict.get("why") or inner_dict.get("message") or "RecruitError")
            slot["skipped_reason"] = f"error:{why}"
            return [
                SemanticEvent(
                    kind="recruit.error",
                    text=f"公招槽位 #{slot['index']} 识别异常：{why}",
                    data={"index": slot["index"], "why": why},
                    ts=ts,
                )
            ]

        return []

    def progress(self) -> dict[str, Any]:
        return {
            "slots_processed": len(self._slots),
            "permits_left": self._permits_left,
        }

    def state(self) -> dict[str, Any]:
        return {
            "slots": copy.deepcopy(self._slots),
            "permits_left": self._permits_left,
            "box_ref": self._box_ref,
        }


def apply_box_overlay_to_slots(
    slots: list[dict[str, Any]],
    *,
    box_store: BoxStore,
    box_ref: str | None = None,
    device_uuid: str | None = None,
) -> tuple[list[dict[str, Any]], str | None]:
    """Overlay Box ownership & NEW/MAX potential marks onto every candidate operator.

    Returns `(annotated_slots, resolved_box_ref)`.
    """
    target_ref = box_ref if box_ref is not None else "latest"
    is_latest = target_ref == "latest" or target_ref.startswith("latest:")

    resolved_ref: str | None = None
    try:
        resolved_ref = box_store.resolve_ref(target_ref, device_uuid=device_uuid)
    except MaacpError as exc:
        if exc.code == ErrorCode.REF_NOT_FOUND and is_latest:
            resolved_ref = None
        else:
            raise

    result_slots = copy.deepcopy(slots)
    for slot in result_slots:
        combos = slot.get("combos")
        if not isinstance(combos, list):
            continue
        for combo in combos:
            if not isinstance(combo, dict):
                continue
            opers = combo.get("opers")
            if not isinstance(opers, list):
                continue
            combo["opers"] = overlay_recruit(
                box_store,
                opers,
                box_ref=resolved_ref if resolved_ref is not None else target_ref,
                device_uuid=device_uuid,
            )

    return result_slots, resolved_ref


class RecruitTaskSpec(TaskSpec):
    """`Recruit`（公开招募）TaskSpec."""

    type: ClassVar[TaskType] = "Recruit"
    title: ClassVar[str] = "公开招募"
    long_running: ClassVar[bool] = False
    summary_fields: ClassVar[tuple[str, ...]] = ("slots", "permits_left", "box_ref")

    def schema(self) -> dict[str, Any]:
        return copy.deepcopy(_load_schema())

    def examples(self) -> list[dict[str, Any]]:
        return [
            {
                "select": [4, 5, 6],
                "confirm": [3, 4],
                "refresh": True,
                "times": 4,
                "box_ref": "latest",
            }
        ]

    def prepare(self, params: dict[str, Any], ctx: PrepareContext) -> PreparedTask:
        validated = self.validate(params)
        box_ref = validated.get("box_ref")
        if (
            isinstance(box_ref, str)
            and box_ref
            and box_ref != "latest"
            and not box_ref.startswith("latest:")
            and ctx.refs is not None
        ):
            # Fail fast if an explicit box_ref does not exist
            BoxStore(ctx.refs).resolve_ref(box_ref, device_uuid=ctx.device_uuid)

        ext_keys = set(self.maacp_extensions)
        core_params = {k: v for k, v in validated.items() if k not in ext_keys}
        return PreparedTask(
            core_type=self.type,
            core_params=core_params,
            effective_params=validated,
            warnings=self.warnings(validated),
            metadata={"box_ref": box_ref},
        )

    def post_run(
        self,
        parser_state: dict[str, Any],
        common: dict[str, Any],
        prepared: PreparedTask,
        ctx: PrepareContext,
    ) -> dict[str, str] | None:
        """Apply `maacp.box.overlay` NEW/MAX annotations onto recruit combos."""
        if ctx.refs is None:
            return None
        slots = parser_state.get("slots")
        if not isinstance(slots, list):
            return None

        box_store = BoxStore(ctx.refs)
        requested_ref = prepared.metadata.get("box_ref")
        annotated_slots, resolved_ref = apply_box_overlay_to_slots(
            slots,
            box_store=box_store,
            box_ref=requested_ref if isinstance(requested_ref, str) else None,
            device_uuid=ctx.device_uuid,
        )
        parser_state["slots"] = annotated_slots
        parser_state["box_ref"] = resolved_ref
        return None

    def new_parser(self) -> EventParser:
        return RecruitEventParser()

    def summarize(
        self,
        parser_state: dict[str, Any],
        common: dict[str, Any],
    ) -> dict[str, Any]:
        return {
            "slots": copy.deepcopy(parser_state.get("slots", [])),
            "permits_left": parser_state.get("permits_left"),
            "box_ref": parser_state.get("box_ref"),
        }


__all__ = [
    "KEY_TASKS",
    "RecruitEventParser",
    "RecruitTaskSpec",
    "apply_box_overlay_to_slots",
]
