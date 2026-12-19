# SPDX-License-Identifier: AGPL-3.0-only
"""Mall task specification, event parser, and summary builder (MCP_SPEC.md §5)."""

from __future__ import annotations

import copy
import json
from functools import lru_cache
from pathlib import Path
from typing import Any, ClassVar

from maacp.core.enums import AsstMsg
from maacp.runs.events import extract_process_task_info
from maacp.tasks.base import EventParser, SemanticEvent, TaskSpec, TaskType
from maacp.tasks.key_tasks import MALL_KEY_TASKS, matches_any_prefix

# Canonical key-task table referenced by MCP_SPEC.md §5.3 (`tasks/mall.py::KEY_TASKS`)
KEY_TASKS: dict[str, tuple[str, ...]] = dict(MALL_KEY_TASKS)
_SCHEMA_PATH = Path(__file__).resolve().parent / "schemas" / "Mall.json"


@lru_cache(maxsize=1)
def _load_schema() -> dict[str, Any]:
    return json.loads(_SCHEMA_PATH.read_text(encoding="utf-8"))


class MallEventParser(EventParser):
    """Stateful parser for `Mall` key-task progress counts."""

    def __init__(self) -> None:
        self._counts: dict[str, int] = {
            "visit_friends": 0,
            "shopping": 0,
            "purchase_clicks": 0,
            "credit_fight": 0,
        }

    def feed(self, msg: int, details: dict[str, Any], ts: str) -> list[SemanticEvent]:
        if msg == int(AsstMsg.SubTaskStart):
            task_name, _ = extract_process_task_info(details)
            if task_name:
                for group, prefixes in KEY_TASKS.items():
                    if matches_any_prefix(task_name, prefixes):
                        self._counts[group] = self._counts.get(group, 0) + 1
        return []

    def progress(self) -> dict[str, Any]:
        return {
            "visited_friends": self._counts["visit_friends"] > 0,
            "shopping_done": self._counts["shopping"] > 0 or self._counts["purchase_clicks"] > 0,
            "purchase_clicks": self._counts["purchase_clicks"],
            "credit_fight_done": self._counts["credit_fight"] > 0,
        }

    def state(self) -> dict[str, Any]:
        return {"counts": dict(self._counts)}


class MallTaskSpec(TaskSpec):
    """`Mall`（信用商店）TaskSpec."""

    type: ClassVar[TaskType] = "Mall"
    title: ClassVar[str] = "信用商店"
    long_running: ClassVar[bool] = False
    summary_fields: ClassVar[tuple[str, ...]] = (
        "visited_friends",
        "shopping_done",
        "purchase_clicks",
        "credit_fight_done",
    )

    def schema(self) -> dict[str, Any]:
        return copy.deepcopy(_load_schema())

    def examples(self) -> list[dict[str, Any]]:
        return [
            {
                "visit_friends": True,
                "shopping": True,
                "buy_first": ["招聘许可", "龙门币"],
                "blacklist": ["碳", "家具零件"],
            }
        ]

    def new_parser(self) -> EventParser:
        return MallEventParser()

    def summarize(
        self,
        parser_state: dict[str, Any],
        common: dict[str, Any],
    ) -> dict[str, Any]:
        raw_counts = parser_state.get("counts")
        counts = dict(raw_counts) if isinstance(raw_counts, dict) else {}
        raw_proc = common.get("process_counts")
        process_counts: dict[str, Any] = raw_proc if isinstance(raw_proc, dict) else {}
        missing_groups = set(parser_state.get("_missing_key_tasks", ()))

        def _group_count(group: str) -> int:
            parser_val = int(counts.get(group, 0))
            proc_val = sum(
                int(cnt)
                for name, cnt in process_counts.items()
                if matches_any_prefix(name, KEY_TASKS[group])
            )
            return max(parser_val, proc_val)

        visit_cnt = _group_count("visit_friends")
        shopping_cnt = _group_count("shopping")
        purchase_cnt = _group_count("purchase_clicks")
        fight_cnt = _group_count("credit_fight")

        visited_friends: bool | None = (
            None if "visit_friends" in missing_groups and visit_cnt == 0 else visit_cnt > 0
        )
        purchase_clicks: int | None = (
            None if "purchase_clicks" in missing_groups and purchase_cnt == 0 else purchase_cnt
        )
        shopping_done: bool | None
        if (
            "shopping" in missing_groups
            and "purchase_clicks" in missing_groups
            and shopping_cnt == 0
            and purchase_cnt == 0
        ):
            shopping_done = None
        else:
            shopping_done = shopping_cnt > 0 or purchase_cnt > 0

        credit_fight_done: bool | None = (
            None if "credit_fight" in missing_groups and fight_cnt == 0 else fight_cnt > 0
        )

        return {
            "visited_friends": visited_friends,
            "shopping_done": shopping_done,
            "purchase_clicks": purchase_clicks,
            "credit_fight_done": credit_fight_done,
        }


__all__ = ["KEY_TASKS", "MallEventParser", "MallTaskSpec"]
