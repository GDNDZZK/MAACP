# SPDX-License-Identifier: AGPL-3.0-only
"""StartUp task specification, event parser, and summary builder (MCP_SPEC.md §5)."""

from __future__ import annotations

import copy
import json
from functools import lru_cache
from pathlib import Path
from typing import Any, ClassVar

from maacp.core.enums import AsstMsg
from maacp.runs.events import extract_process_task_info
from maacp.tasks.base import EventParser, SemanticEvent, TaskSpec, TaskType
from maacp.tasks.key_tasks import STARTUP_KEY_TASKS, matches_any_prefix

KEY_TASKS: dict[str, tuple[str, ...]] = dict(STARTUP_KEY_TASKS)
_SCHEMA_PATH = Path(__file__).resolve().parent / "schemas" / "StartUp.json"


@lru_cache(maxsize=1)
def _load_schema() -> dict[str, Any]:
    return json.loads(_SCHEMA_PATH.read_text(encoding="utf-8"))


class StartUpEventParser(EventParser):
    """Stateful parser for `StartUp` callbacks."""

    def __init__(self) -> None:
        self._game_started_hits: int = 0
        self._account_switched_hits: int = 0
        self._chain_completed: bool = False

    def feed(self, msg: int, details: dict[str, Any], ts: str) -> list[SemanticEvent]:
        if msg == int(AsstMsg.SubTaskStart):
            task_name, _ = extract_process_task_info(details)
            if task_name:
                if matches_any_prefix(task_name, KEY_TASKS["start_game"]):
                    self._game_started_hits += 1
                if matches_any_prefix(task_name, KEY_TASKS["account_switch"]):
                    self._account_switched_hits += 1
        elif msg == int(AsstMsg.TaskChainCompleted):
            self._chain_completed = True
        return []

    def progress(self) -> dict[str, Any]:
        return {
            "game_started": self._game_started_hits > 0,
            "account_switched": self._account_switched_hits > 0,
            "reached_home": self._chain_completed,
        }

    def state(self) -> dict[str, Any]:
        return {
            "game_started_hits": self._game_started_hits,
            "account_switched_hits": self._account_switched_hits,
            "chain_completed": self._chain_completed,
        }


class StartUpTaskSpec(TaskSpec):
    """`StartUp`（开始唤醒）TaskSpec."""

    type: ClassVar[TaskType] = "StartUp"
    title: ClassVar[str] = "开始唤醒"
    long_running: ClassVar[bool] = False
    summary_fields: ClassVar[tuple[str, ...]] = (
        "client_type",
        "game_started",
        "account_switched",
        "reached_home",
    )

    def schema(self) -> dict[str, Any]:
        return copy.deepcopy(_load_schema())

    def examples(self) -> list[dict[str, Any]]:
        return [
            {"client_type": "Official", "start_game_enabled": True},
            {"client_type": "Bilibili", "start_game_enabled": True, "account_name": "doctor"},
        ]

    def new_parser(self) -> EventParser:
        return StartUpEventParser()

    def summarize(
        self,
        parser_state: dict[str, Any],
        common: dict[str, Any],
    ) -> dict[str, Any]:
        raw_params = common.get("params")
        params: dict[str, Any] = raw_params if isinstance(raw_params, dict) else {}
        raw_counts = common.get("process_counts")
        process_counts: dict[str, Any] = raw_counts if isinstance(raw_counts, dict) else {}
        missing_groups = set(parser_state.get("_missing_key_tasks", ()))

        start_hits = int(parser_state.get("game_started_hits", 0))
        if start_hits == 0:
            start_hits = sum(
                int(cnt)
                for name, cnt in process_counts.items()
                if matches_any_prefix(name, KEY_TASKS["start_game"])
            )

        acct_hits = int(parser_state.get("account_switched_hits", 0))
        if acct_hits == 0:
            acct_hits = sum(
                int(cnt)
                for name, cnt in process_counts.items()
                if matches_any_prefix(name, KEY_TASKS["account_switch"])
            )

        game_started: bool | None
        if "start_game" in missing_groups and start_hits == 0:
            game_started = None
        else:
            game_started = start_hits > 0

        account_name = params.get("account_name")
        account_requested = isinstance(account_name, str) and bool(account_name.strip())
        account_switched: bool | None
        if not account_requested or ("account_switch" in missing_groups and acct_hits == 0):
            account_switched = None
        else:
            account_switched = acct_hits > 0

        reached_home = common.get("status") == "succeeded"

        return {
            "client_type": params.get("client_type"),
            "game_started": game_started,
            "account_switched": account_switched,
            "reached_home": reached_home,
        }


__all__ = ["KEY_TASKS", "StartUpEventParser", "StartUpTaskSpec"]
