# SPDX-License-Identifier: AGPL-3.0-only
"""Award task specification, event parser, and summary builder (MCP_SPEC.md §5)."""

from __future__ import annotations

import copy
import json
from functools import lru_cache
from pathlib import Path
from typing import Any, ClassVar

from maacp.core.enums import AsstMsg
from maacp.runs.events import extract_process_task_info
from maacp.tasks.base import EventParser, SemanticEvent, TaskSpec, TaskType
from maacp.tasks.key_tasks import AWARD_KEY_TASKS, matches_any_prefix

KEY_TASKS: dict[str, tuple[str, ...]] = dict(AWARD_KEY_TASKS)
AWARD_FLAGS: tuple[str, ...] = (
    "award",
    "mail",
    "recruit",
    "orundum",
    "mining",
    "specialaccess",
    "signinevent",
)
AWARD_DEFAULTS: dict[str, bool] = {
    "award": True,
    "mail": False,
    "recruit": False,
    "orundum": False,
    "mining": False,
    "specialaccess": False,
    "signinevent": False,
}
_SUBTASK_NAME_TO_FLAG: dict[str, str] = {
    "award": "award",
    "mail": "mail",
    "recruit": "recruit",
    "orundum": "orundum",
    "mining": "mining",
    "specialaccess": "specialaccess",
    "signinevent": "signinevent",
}

_SCHEMA_PATH = Path(__file__).resolve().parent / "schemas" / "Award.json"


@lru_cache(maxsize=1)
def _load_schema() -> dict[str, Any]:
    return json.loads(_SCHEMA_PATH.read_text(encoding="utf-8"))


def _match_flag_from_name(name: str) -> str | None:
    if not name:
        return None
    lower = name.strip().lower()
    if lower in _SUBTASK_NAME_TO_FLAG:
        return _SUBTASK_NAME_TO_FLAG[lower]
    for flag, prefixes in KEY_TASKS.items():
        if matches_any_prefix(name, prefixes):
            return flag
    return None


class AwardEventParser(EventParser):
    """Stateful parser tracking completion/failure of each Award sub-activity."""

    def __init__(self) -> None:
        self._completed_flags: set[str] = set()
        self._failed_flags: set[str] = set()
        self._started_flags: set[str] = set()

    def feed(self, msg: int, details: dict[str, Any], ts: str) -> list[SemanticEvent]:
        task_name, _ = extract_process_task_info(details)
        subtask_name = str(details.get("subtask") or "")
        flag = _match_flag_from_name(task_name or subtask_name)

        if flag is None:
            return []

        if msg == int(AsstMsg.SubTaskStart):
            self._started_flags.add(flag)
        elif msg == int(AsstMsg.SubTaskCompleted):
            self._completed_flags.add(flag)
        elif msg == int(AsstMsg.SubTaskError):
            self._failed_flags.add(flag)
        return []

    def progress(self) -> dict[str, Any]:
        return {
            "completed": sorted(self._completed_flags),
            "failed": sorted(self._failed_flags),
        }

    def state(self) -> dict[str, Any]:
        return {
            "started": sorted(self._started_flags),
            "completed": sorted(self._completed_flags),
            "failed": sorted(self._failed_flags),
        }


class AwardTaskSpec(TaskSpec):
    """`Award`（领取奖励）TaskSpec."""

    type: ClassVar[TaskType] = "Award"
    title: ClassVar[str] = "领取奖励"
    long_running: ClassVar[bool] = False
    summary_fields: ClassVar[tuple[str, ...]] = ("claimed",)

    def schema(self) -> dict[str, Any]:
        return copy.deepcopy(_load_schema())

    def examples(self) -> list[dict[str, Any]]:
        return [
            {"award": True, "mail": True, "recruit": False, "signinevent": True},
        ]

    def notes(self) -> list[str]:
        return [
            (
                "recruit 字段仅领取限定池每日免费单抽，不消耗合成玉或寻访凭证，"
                "不属于抽卡强制约束范围。"
            ),
        ]

    def new_parser(self) -> EventParser:
        return AwardEventParser()

    def summarize(
        self,
        parser_state: dict[str, Any],
        common: dict[str, Any],
    ) -> dict[str, Any]:
        raw_params = common.get("params")
        params: dict[str, Any] = raw_params if isinstance(raw_params, dict) else {}
        status = str(common.get("status") or "")
        completed = set(parser_state.get("completed", ()))
        started = set(parser_state.get("started", ()))
        failed = set(parser_state.get("failed", ()))
        raw_proc = common.get("process_counts")
        process_counts: dict[str, Any] = raw_proc if isinstance(raw_proc, dict) else {}

        # Also infer started/hit flags from process_counts if present
        for proc_name, cnt in process_counts.items():
            if int(cnt) > 0:
                matched = _match_flag_from_name(proc_name)
                if matched:
                    started.add(matched)

        claimed: dict[str, bool | None] = {}
        for flag in AWARD_FLAGS:
            enabled = bool(params.get(flag, AWARD_DEFAULTS[flag]))
            if not enabled:
                claimed[flag] = None
            elif flag in failed:
                claimed[flag] = False
            elif flag in completed or (status == "succeeded" and (flag in started or not started)):
                claimed[flag] = True
            else:
                claimed[flag] = False

        return {"claimed": claimed}


__all__ = [
    "AWARD_DEFAULTS",
    "AWARD_FLAGS",
    "KEY_TASKS",
    "AwardEventParser",
    "AwardTaskSpec",
]
