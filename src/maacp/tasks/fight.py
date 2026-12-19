# SPDX-License-Identifier: AGPL-3.0-only
"""Fight task specification, event parser, policy warnings, and summary builder (MCP_SPEC.md §5)."""

from __future__ import annotations

import copy
import json
from collections.abc import Mapping
from functools import lru_cache
from pathlib import Path
from typing import Any, ClassVar

from maacp.core.enums import AsstMsg
from maacp.errors import WarningDict
from maacp.runs.events import extract_process_task_info
from maacp.tasks.base import (
    EventParser,
    PrepareContext,
    PreparedTask,
    SemanticEvent,
    TaskSpec,
    TaskType,
)
from maacp.tasks.key_tasks import FIGHT_KEY_TASKS, matches_any_prefix
from maacp.tasks.policy import (
    POLICY_STONE_GACHA,
    REPORT_BOOLEAN_FIELDS,
    check_fight_policy_warnings,
)

KEY_TASKS: dict[str, tuple[str, ...]] = dict(FIGHT_KEY_TASKS)
MAX_PER_RUN_ENTRIES = 50
_DEFAULT_MAX_TIMES = 2147483647
_SCHEMA_PATH = Path(__file__).resolve().parent / "schemas" / "Fight.json"

_SANITY_EXHAUSTED_TASKS: tuple[str, ...] = (
    "StoneCancel",
    "MedicineCancel",
    "UseMedicineCancel",
    "SanityExhausted",
    "NoSanity",
)


@lru_cache(maxsize=1)
def _load_base_schema() -> dict[str, Any]:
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


def _normalize_drop_item(raw: Any) -> dict[str, Any] | None:
    if not isinstance(raw, Mapping):
        return None
    item_id = str(raw.get("itemId") or raw.get("item_id") or raw.get("id") or "").strip()
    name = str(raw.get("itemName") or raw.get("name") or "").strip()
    quantity = _to_int(raw.get("quantity", raw.get("count", 0)), default=0)
    if not item_id and not name:
        return None
    return {"item_id": item_id, "name": name, "quantity": quantity}


def _format_stars(stars: int) -> str:
    star_labels = {1: "一星", 2: "二星", 3: "三星"}
    return star_labels.get(stars, f"{stars}星") if stars > 0 else "通关"


class FightEventParser(EventParser):
    """Stateful parser for `Fight` callbacks (`StageDrops`, process counts, annihilation)."""

    def __init__(self) -> None:
        self._stage: dict[str, str] | None = None
        self._runs: int = 0
        self._medicine_used: int = 0
        self._stone_used: int = 0
        self._series_seen: list[int] = []
        self._drops_total: list[dict[str, Any]] = []
        self._drops_acc: dict[str, dict[str, Any]] = {}
        self._per_run: list[dict[str, Any]] = []
        self._annihilation_weekly: list[int] | None = None
        self._sanity_exhausted: bool = False
        self._drops_reached_signal: bool = False
        self._times_reached_signal: bool = False
        self.handled_last_extra: bool = False

    def feed(self, msg: int, details: dict[str, Any], ts: str) -> list[SemanticEvent]:
        self.handled_last_extra = False

        if msg == int(AsstMsg.SubTaskStart):
            task_name, _ = extract_process_task_info(details)
            if task_name:
                if matches_any_prefix(task_name, KEY_TASKS["start_battle"]):
                    self._runs += 1
                elif matches_any_prefix(task_name, KEY_TASKS["medicine_confirm"]):
                    self._medicine_used += 1
                elif matches_any_prefix(task_name, KEY_TASKS["stone_confirm"]):
                    self._stone_used += 1
                elif matches_any_prefix(task_name, _SANITY_EXHAUSTED_TASKS):
                    self._sanity_exhausted = True
            return []

        if msg != int(AsstMsg.SubTaskExtraInfo):
            return []

        what = str(details.get("what") or "")
        inner = details.get("details")
        inner_dict = inner if isinstance(inner, Mapping) else {}

        if what == "StageDrops":
            self.handled_last_extra = True
            return self._handle_stage_drops(inner_dict, ts)

        if what in {"AnnihilationWeekly", "AnnihilationInfo"}:
            self.handled_last_extra = True
            return self._handle_annihilation_weekly(inner_dict, ts)

        if what in {"SanityExhausted", "NoSanity"}:
            self.handled_last_extra = True
            self._sanity_exhausted = True
            return [
                SemanticEvent(
                    kind="fight.sanity_exhausted",
                    text="理智耗尽，结束作战",
                    data=dict(inner_dict),
                    ts=ts,
                )
            ]

        if what == "DropsReached":
            self.handled_last_extra = True
            self._drops_reached_signal = True
            return [
                SemanticEvent(
                    kind="fight.drops_reached",
                    text="已达到目标掉落数量",
                    data=dict(inner_dict),
                    ts=ts,
                )
            ]

        if what == "TimesReached":
            self.handled_last_extra = True
            self._times_reached_signal = True
            return [
                SemanticEvent(
                    kind="fight.times_reached",
                    text="已达到设定作战次数",
                    data=dict(inner_dict),
                    ts=ts,
                )
            ]

        return []

    def _handle_stage_drops(
        self,
        inner: Mapping[str, Any],
        ts: str,
    ) -> list[SemanticEvent]:
        raw_stage = inner.get("stage")
        if isinstance(raw_stage, Mapping):
            code = str(raw_stage.get("stageCode") or raw_stage.get("code") or "").strip()
            stage_id = str(raw_stage.get("stageId") or raw_stage.get("id") or "").strip()
            if code or stage_id:
                self._stage = {"code": code, "id": stage_id}

        stars = _to_int(inner.get("stars"), default=0)

        raw_cur = inner.get("cur_times")
        cur_times: int | None = None
        if isinstance(raw_cur, int) and not isinstance(raw_cur, bool):
            cur_times = raw_cur
            self._series_seen.append(cur_times)

        raw_drops = inner.get("drops")
        run_drops: list[dict[str, Any]] = []
        if isinstance(raw_drops, list):
            for entry in raw_drops:
                norm = _normalize_drop_item(entry)
                if norm is not None:
                    run_drops.append(norm)
                    key = norm["item_id"] or norm["name"]
                    existing = self._drops_acc.get(key)
                    if existing is None:
                        self._drops_acc[key] = dict(norm)
                    else:
                        existing["quantity"] += norm["quantity"]
                        if norm["name"] and not existing["name"]:
                            existing["name"] = norm["name"]

        if len(self._per_run) < MAX_PER_RUN_ENTRIES:
            self._per_run.append({"stars": stars, "drops": run_drops})

        raw_stats = inner.get("stats")
        if isinstance(raw_stats, list):
            parsed_stats: list[dict[str, Any]] = []
            for entry in raw_stats:
                norm = _normalize_drop_item(entry)
                if norm is not None:
                    parsed_stats.append(norm)
            self._drops_total = parsed_stats

        # Check optional annihilation weekly field inside StageDrops
        raw_weekly = inner.get("annihilation_weekly")
        if (
            isinstance(raw_weekly, list)
            and len(raw_weekly) == 2
            and all(isinstance(v, int) and not isinstance(v, bool) for v in raw_weekly)
        ):
            self._annihilation_weekly = [raw_weekly[0], raw_weekly[1]]

        stage_code = self._stage["code"] if self._stage and self._stage["code"] else "关卡"
        times_label = f"×{cur_times}" if cur_times is not None else f"×{len(self._per_run)}"
        drop_text = "、".join(
            f"{d['name'] or d['item_id']}×{d['quantity']}" for d in run_drops
        )
        text = f"{stage_code} {times_label} {_format_stars(stars)}"
        if drop_text:
            text += f"：{drop_text}"

        event_data: dict[str, Any] = {
            "stage": dict(self._stage) if self._stage else {"code": "", "id": ""},
            "stars": stars,
            "drops": run_drops,
        }
        if cur_times is not None:
            event_data["cur_times"] = cur_times
        return [SemanticEvent(kind="fight.drops", text=text, data=event_data, ts=ts)]

    def _handle_annihilation_weekly(
        self,
        inner: Mapping[str, Any],
        ts: str,
    ) -> list[SemanticEvent]:
        weekly: list[int] | None = None
        raw_list = inner.get("weekly") or inner.get("annihilation_weekly")
        if isinstance(raw_list, list) and len(raw_list) == 2:
            weekly = [_to_int(raw_list[0]), _to_int(raw_list[1])]
        elif "done" in inner and "cap" in inner:
            weekly = [_to_int(inner["done"]), _to_int(inner["cap"])]
        elif "current" in inner and "total" in inner:
            weekly = [_to_int(inner["current"]), _to_int(inner["total"])]

        if weekly is not None:
            self._annihilation_weekly = weekly
            return [
                SemanticEvent(
                    kind="fight.annihilation_weekly",
                    text=f"剿灭周常进度：{weekly[0]}/{weekly[1]}",
                    data={"annihilation_weekly": weekly},
                    ts=ts,
                )
            ]
        return []

    def progress(self) -> dict[str, Any]:
        drops_total = (
            list(self._drops_total)
            if self._drops_total
            else list(self._drops_acc.values())
        )
        return {
            "stage": dict(self._stage) if self._stage else None,
            "runs": self._runs,
            "medicine_used": self._medicine_used,
            "stone_used": self._stone_used,
            "drops_total": drops_total,
        }

    def state(self) -> dict[str, Any]:
        drops_total = (
            list(self._drops_total)
            if self._drops_total
            else list(self._drops_acc.values())
        )
        return {
            "stage": dict(self._stage) if self._stage else None,
            "runs": self._runs,
            "medicine_used": self._medicine_used,
            "stone_used": self._stone_used,
            "series_seen": list(self._series_seen),
            "drops_total": drops_total,
            "per_run": list(self._per_run),
            "annihilation_weekly": (
                list(self._annihilation_weekly) if self._annihilation_weekly is not None else None
            ),
            "sanity_exhausted": self._sanity_exhausted,
            "drops_reached_signal": self._drops_reached_signal,
            "times_reached_signal": self._times_reached_signal,
        }


class FightTaskSpec(TaskSpec):
    """`Fight`（理智作战）TaskSpec."""

    type: ClassVar[TaskType] = "Fight"
    title: ClassVar[str] = "理智作战"
    long_running: ClassVar[bool] = True
    summary_fields: ClassVar[tuple[str, ...]] = (
        "stage",
        "runs",
        "medicine_used",
        "stone_used",
        "series_seen",
        "drops_total",
        "per_run",
        "annihilation_weekly",
        "stop_reason",
    )

    def schema(self) -> dict[str, Any]:
        data = copy.deepcopy(_load_base_schema())
        # Always compose mandatory policy text directly from the canonical constant
        data["description"] = (
            "理智作战：自动导航至目标关卡并重复刷取，支持理智药、连战次数、掉落目标与剿灭。\n"
            f"{POLICY_STONE_GACHA}"
        )
        props = data.get("properties")
        if isinstance(props, dict) and isinstance(props.get("stone"), dict):
            props["stone"]["description"] = f"最大碎石数量。{POLICY_STONE_GACHA}"
        return data

    def examples(self) -> list[dict[str, Any]]:
        return [
            {"stage": "1-7", "times": 5, "medicine": 0, "stone": 0},
            {"stage": "CE-6", "series": 6, "medicine": 2, "stone": 0},
        ]

    def notes(self) -> list[str]:
        return [
            POLICY_STONE_GACHA,
            "stage 字段运行中不可变；medicine/stone/times/series/drops 支持 run_update_params。",
        ]

    def warnings(self, params: dict[str, Any]) -> list[WarningDict]:
        result = super().warnings(params)
        result.extend(check_fight_policy_warnings(params))
        return result

    def prepare(self, params: dict[str, Any], ctx: PrepareContext) -> PreparedTask:
        validated = self.validate(params)
        all_warnings = self.warnings(validated)

        ext_keys = set(self.maacp_extensions)
        core_params = {k: v for k, v in validated.items() if k not in ext_keys}

        # Never block stone > 0 (policy is non-blocking with STONE_USE_REQUESTED warning).
        # Force report_to_penguin / report_to_yituliu to False when enabled so MaaCore
        # does not trigger unsupported ReportRequest telemetry callbacks.
        for report_field in REPORT_BOOLEAN_FIELDS:
            if core_params.get(report_field) is True:
                core_params[report_field] = False

        return PreparedTask(
            core_type=self.type,
            core_params=core_params,
            effective_params=validated,
            warnings=all_warnings,
        )

    def prepare_update(
        self,
        merged_params: dict[str, Any],
        patch: Mapping[str, Any],
        ctx: PrepareContext,
        *,
        core_params: Mapping[str, Any] | None = None,
    ) -> PreparedTask:
        prepared = super().prepare_update(
            merged_params,
            patch,
            ctx,
            core_params=core_params,
        )
        for report_field in REPORT_BOOLEAN_FIELDS:
            if prepared.core_params.get(report_field) is True:
                prepared.core_params[report_field] = False
        return prepared

    def new_parser(self) -> EventParser:
        return FightEventParser()

    def summarize(
        self,
        parser_state: dict[str, Any],
        common: dict[str, Any],
    ) -> dict[str, Any]:
        raw_params = common.get("params")
        params: dict[str, Any] = raw_params if isinstance(raw_params, dict) else {}
        raw_counts = common.get("process_counts")
        process_counts: dict[str, Any] = raw_counts if isinstance(raw_counts, dict) else {}

        runs = max(
            int(parser_state.get("runs", 0)),
            int(process_counts.get("StartButton2", 0)),
        )
        medicine_used = max(
            int(parser_state.get("medicine_used", 0)),
            int(process_counts.get("MedicineConfirm", 0)),
        )
        stone_used = max(
            int(parser_state.get("stone_used", 0)),
            int(process_counts.get("StoneConfirm", 0)),
        )

        stage = parser_state.get("stage")
        if not isinstance(stage, dict):
            stage = {"code": str(params.get("stage") or ""), "id": ""}

        drops_total = list(parser_state.get("drops_total", []))
        per_run = list(parser_state.get("per_run", []))[:MAX_PER_RUN_ENTRIES]
        series_seen = list(parser_state.get("series_seen", []))
        annihilation_weekly = parser_state.get("annihilation_weekly")

        stop_reason = self._determine_stop_reason(
            status=str(common.get("status") or ""),
            params=params,
            runs=runs,
            drops_total=drops_total,
            parser_state=parser_state,
        )

        return {
            "stage": {"code": str(stage.get("code", "")), "id": str(stage.get("id", ""))},
            "runs": runs,
            "medicine_used": medicine_used,
            "stone_used": stone_used,
            "series_seen": series_seen,
            "drops_total": drops_total,
            "per_run": per_run,
            "annihilation_weekly": annihilation_weekly,
            "stop_reason": stop_reason,
        }

    @staticmethod
    def _determine_stop_reason(
        *,
        status: str,
        params: Mapping[str, Any],
        runs: int,
        drops_total: list[dict[str, Any]],
        parser_state: Mapping[str, Any],
    ) -> str:
        if status == "stopped":
            return "stopped"
        if status in {"failed", "crashed"}:
            return "error"

        if parser_state.get("sanity_exhausted"):
            return "sanity_exhausted"

        target_drops = params.get("drops")
        if isinstance(target_drops, Mapping) and target_drops:
            got_by_id = {
                str(item.get("item_id", "")): int(item.get("quantity", 0))
                for item in drops_total
                if isinstance(item, Mapping)
            }
            if all(
                got_by_id.get(str(item_id), 0) >= _to_int(target_qty, default=1)
                for item_id, target_qty in target_drops.items()
            ):
                return "drops_reached"

        raw_times = params.get("times")
        if (
            isinstance(raw_times, int)
            and not isinstance(raw_times, bool)
            and 0 < raw_times < _DEFAULT_MAX_TIMES
            and runs >= raw_times
        ):
            return "times_reached"

        if parser_state.get("drops_reached_signal"):
            return "drops_reached"
        if parser_state.get("times_reached_signal"):
            return "times_reached"

        return "completed"


__all__ = ["KEY_TASKS", "FightEventParser", "FightTaskSpec"]
