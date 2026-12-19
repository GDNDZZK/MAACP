# SPDX-License-Identifier: AGPL-3.0-only
"""Roguelike (Integrated Strategies / 集成战略) TaskSpec and EventParser.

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

_SCHEMA_PATH = Path(__file__).resolve().parent / "schemas" / "Roguelike.json"

KEY_TASKS: dict[str, tuple[str, ...]] = {
    "explorations": ("StartExplore",),
    "battles_won": ("MissionCompletedFlag",),
    "battles_lost": ("MissionFailedFlag",),
    "abandoned": ("ExitThenAbandon",),
    "invest_times": ("StageTraderInvestConfirm",),
    "invest_full": ("StageTraderInvestSystemFull",),
}

NODE_KEY_TASKS: dict[str, tuple[str, ...]] = {
    "trader": ("StageTraderEnter", "StageTrader"),
    "safehouse": ("StageSafeHouseEnter", "StageSafeHouse"),
    "encounter": ("StageEncounterEnter", "StageEncounter"),
    "combat": ("StageCombatDpsEnter", "StageCombatOps", "StageCombat"),
    "emergency": ("StageEmergencyDpsEnter", "StageEmergencyOps", "StageEmergency"),
    "dreadful_foe": ("StageDreadfulFoeEnter", "StageDreadfulFoe"),
}


@lru_cache(maxsize=1)
def _load_schema() -> dict[str, Any]:
    return json.loads(_SCHEMA_PATH.read_text(encoding="utf-8"))


def _extract_process_task(details: dict[str, Any]) -> tuple[str | None, int]:
    """Extract `(task_name, exec_times)` from a `ProcessTask` SubTaskStart payload."""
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


def _match_node_type(task_name: str) -> str | None:
    """Return node category if `task_name` represents entering a Roguelike node."""
    # Exact match first
    for node_type, names in NODE_KEY_TASKS.items():
        if task_name in names:
            return node_type
    # Prefix match for theme-specific variants (e.g. StageTraderEnter@Sami)
    for node_type, names in NODE_KEY_TASKS.items():
        for prefix in names:
            if task_name.startswith(f"{prefix}@") or task_name.startswith(f"{prefix}_"):
                return node_type
    return None


class RoguelikeEventParser(EventParser):
    """Stateful event parser for `Roguelike` runs."""

    def __init__(self) -> None:
        self._explorations: int = 0
        self._battles_won: int = 0
        self._battles_lost: int = 0
        self._abandoned: int = 0
        self._invest_times: int = 0
        self._invest_full: bool = False
        self._nodes: dict[str, int] = {
            "trader": 0,
            "safehouse": 0,
            "encounter": 0,
            "combat": 0,
            "emergency": 0,
            "dreadful_foe": 0,
        }
        self._collapsal_paradigms: list[str] = []
        self._routing_restarts: int = 0
        self._blackflow: dict[str, Any] | None = None

    def _add_paradigm(self, name: str) -> None:
        clean = name.strip()
        if clean and clean not in self._collapsal_paradigms:
            self._collapsal_paradigms.append(clean)

    def feed(self, msg: int, details: dict[str, Any], ts: str) -> list[SemanticEvent]:
        events: list[SemanticEvent] = []

        if msg == AsstMsg.SubTaskStart:
            task_name, exec_times = _extract_process_task(details)
            if not task_name:
                return events

            matched_step = False
            if task_name in KEY_TASKS["explorations"]:
                self._explorations += 1
                matched_step = True
            elif task_name in KEY_TASKS["battles_won"]:
                self._battles_won += 1
                matched_step = True
            elif task_name in KEY_TASKS["battles_lost"]:
                self._battles_lost += 1
                matched_step = True
            elif task_name in KEY_TASKS["abandoned"]:
                self._abandoned += 1
                matched_step = True
            elif task_name in KEY_TASKS["invest_times"]:
                self._invest_times += 1
                matched_step = True
            elif task_name in KEY_TASKS["invest_full"]:
                self._invest_full = True
                matched_step = True
            else:
                node_type = _match_node_type(task_name)
                if node_type is not None:
                    self._nodes[node_type] += 1
                    matched_step = True

            if matched_step:
                events.append(
                    SemanticEvent(
                        kind="step",
                        text=f"Roguelike: {task_name}",
                        data={"task": task_name, "exec_times": exec_times},
                        ts=ts,
                    )
                )
            return events

        if msg == AsstMsg.TaskChainExtraInfo:
            what = str(details.get("what") or "")
            if what == "RoutingRestart":
                self._routing_restarts += 1
                events.append(
                    SemanticEvent(
                        kind="roguelike.routing_restart",
                        text=f"Roguelike 路由重启 #{self._routing_restarts}",
                        data={
                            "count": self._routing_restarts,
                            "why": details.get("why"),
                            "details": details.get("details"),
                        },
                        ts=ts,
                    )
                )
            return events

        if msg == AsstMsg.SubTaskExtraInfo:
            what = str(details.get("what") or "")
            extra = details.get("details")
            extra_dict = extra if isinstance(extra, dict) else {}

            if what == "BlackFlowStartRun":
                status = str(extra_dict.get("status") or details.get("status") or "unknown")
                raw_rewards = extra_dict.get("rewards", details.get("rewards", []))
                rewards = (
                    [str(r) for r in raw_rewards] if isinstance(raw_rewards, list) else []
                )
                self._blackflow = {"status": status, "rewards": rewards}
                events.append(
                    SemanticEvent(
                        kind="roguelike.blackflow",
                        text=f"BlackFlow 开局状态：{status}",
                        data=dict(self._blackflow),
                        ts=ts,
                    )
                )
            elif what in {"StageTraderInvestSystemFull", "InvestmentFull"}:
                self._invest_full = True
                events.append(
                    SemanticEvent(
                        kind="roguelike.invest_full",
                        text="投资系统已满",
                        data=dict(extra_dict),
                        ts=ts,
                    )
                )
            elif what in {"CollapsalParadigm", "CollapsalParadigms"}:
                raw_list = extra_dict.get("paradigms")
                if isinstance(raw_list, list):
                    for item in raw_list:
                        self._add_paradigm(str(item))
                single = extra_dict.get("paradigm") or extra_dict.get("name")
                if isinstance(single, str):
                    self._add_paradigm(single)
                events.append(
                    SemanticEvent(
                        kind="roguelike.collapsal_paradigm",
                        text=f"检测到坍缩范式：{', '.join(self._collapsal_paradigms)}",
                        data={"collapsal_paradigms": list(self._collapsal_paradigms)},
                        ts=ts,
                    )
                )

        return events

    def progress(self) -> dict[str, Any]:
        return {
            "explorations": self._explorations,
            "battles_won": self._battles_won,
            "battles_lost": self._battles_lost,
            "invest_times": self._invest_times,
            "routing_restarts": self._routing_restarts,
        }

    def state(self) -> dict[str, Any]:
        return {
            "explorations": self._explorations,
            "battles_won": self._battles_won,
            "battles_lost": self._battles_lost,
            "abandoned": self._abandoned,
            "invest_times": self._invest_times,
            "invest_full": self._invest_full,
            "nodes": dict(self._nodes),
            "collapsal_paradigms": list(self._collapsal_paradigms),
            "routing_restarts": self._routing_restarts,
            "blackflow": copy.deepcopy(self._blackflow) if self._blackflow is not None else None,
        }


class RoguelikeTaskSpec(TaskSpec):
    """Specification for the `Roguelike` (Integrated Strategies) MaaCore task."""

    type: ClassVar[TaskType] = "Roguelike"
    title: ClassVar[str] = "集成战略（肉鸽）"
    long_running: ClassVar[bool] = True
    summary_fields: ClassVar[tuple[str, ...]] = (
        "theme",
        "mode",
        "explorations",
        "battles_won",
        "battles_lost",
        "abandoned",
        "invest_times",
        "invest_full",
        "nodes",
        "collapsal_paradigms",
        "routing_restarts",
        "blackflow",
    )

    def schema(self) -> dict[str, Any]:
        return copy.deepcopy(_load_schema())

    def examples(self) -> list[dict[str, Any]]:
        return [
            {
                "theme": "Sami",
                "mode": 0,
                "squad": "指挥分队",
                "roles": "取长补短",
                "core_char": "维什戴尔",
                "starts_count": 5,
            },
            {
                "theme": "JieGarden",
                "mode": 20001,
                "find_playTime_target": 2,
            },
            {
                "theme": "BlackFlow",
                "mode": 30003,
                "blackflow_start_animals": ["swaddled_cat"],
                "blackflow_start_rewards": 15,
                "blackflow_start_utopia": True,
                "blackflow_start_reward_priority": ["ingot", "hope"],
            },
        ]

    def notes(self) -> list[str]:
        return [
            "所有字段均支持运行中通过 run_update_params 修改。",
            "mode=2、3 会被 MaaCore 拒绝，Schema 已直接禁止。",
            (
                "特定模式绑定主题：mode=5→Sami；mode=10001→Sarkaz；"
                "mode=20001→JieGarden+find_playTime_target；mode=30001→BlackFlow；"
                "mode=30003→BlackFlow+blackflow_start_animals+blackflow_start_rewards。"
            ),
        ]

    def new_parser(self) -> EventParser:
        return RoguelikeEventParser()

    def summarize(
        self,
        parser_state: dict[str, Any],
        common: dict[str, Any],
    ) -> dict[str, Any]:
        raw_params = common.get("params")
        params: dict[str, Any] = raw_params if isinstance(raw_params, dict) else {}
        summary: dict[str, Any] = {
            "theme": str(params.get("theme", "Phantom")),
            "mode": int(params.get("mode", 0)),
            "explorations": int(parser_state.get("explorations", 0)),
            "battles_won": int(parser_state.get("battles_won", 0)),
            "battles_lost": int(parser_state.get("battles_lost", 0)),
            "abandoned": int(parser_state.get("abandoned", 0)),
            "invest_times": int(parser_state.get("invest_times", 0)),
            "invest_full": bool(parser_state.get("invest_full", False)),
            "nodes": dict(
                parser_state.get(
                    "nodes",
                    {
                        "trader": 0,
                        "safehouse": 0,
                        "encounter": 0,
                        "combat": 0,
                        "emergency": 0,
                        "dreadful_foe": 0,
                    },
                )
            ),
            "collapsal_paradigms": list(parser_state.get("collapsal_paradigms", [])),
            "routing_restarts": int(parser_state.get("routing_restarts", 0)),
        }
        blackflow = parser_state.get("blackflow")
        if blackflow is not None:
            summary["blackflow"] = blackflow
        return summary


__all__ = [
    "KEY_TASKS",
    "NODE_KEY_TASKS",
    "RoguelikeEventParser",
    "RoguelikeTaskSpec",
]
