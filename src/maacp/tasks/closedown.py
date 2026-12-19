# SPDX-License-Identifier: AGPL-3.0-only
"""CloseDown task specification, event parser, and summary builder (MCP_SPEC.md §5)."""

from __future__ import annotations

import copy
import json
from functools import lru_cache
from pathlib import Path
from typing import Any, ClassVar

from maacp.core.enums import AsstMsg
from maacp.tasks.base import EventParser, SemanticEvent, TaskSpec, TaskType

_SCHEMA_PATH = Path(__file__).resolve().parent / "schemas" / "CloseDown.json"


@lru_cache(maxsize=1)
def _load_schema() -> dict[str, Any]:
    return json.loads(_SCHEMA_PATH.read_text(encoding="utf-8"))


class CloseDownEventParser(EventParser):
    """Stateful parser for `CloseDown` callbacks."""

    def __init__(self) -> None:
        self._closed: bool = False

    def feed(self, msg: int, details: dict[str, Any], ts: str) -> list[SemanticEvent]:
        if msg == int(AsstMsg.TaskChainCompleted):
            self._closed = True
        return []

    def progress(self) -> dict[str, Any]:
        return {"closed": self._closed}

    def state(self) -> dict[str, Any]:
        return {"closed": self._closed}


class CloseDownTaskSpec(TaskSpec):
    """`CloseDown`（关闭游戏）TaskSpec."""

    type: ClassVar[TaskType] = "CloseDown"
    title: ClassVar[str] = "关闭游戏"
    long_running: ClassVar[bool] = False
    summary_fields: ClassVar[tuple[str, ...]] = ("closed",)

    def schema(self) -> dict[str, Any]:
        return copy.deepcopy(_load_schema())

    def examples(self) -> list[dict[str, Any]]:
        return [{"client_type": "Official"}]

    def new_parser(self) -> EventParser:
        return CloseDownEventParser()

    def summarize(
        self,
        parser_state: dict[str, Any],
        common: dict[str, Any],
    ) -> dict[str, Any]:
        closed = common.get("status") == "succeeded"
        return {"closed": closed}


__all__ = ["CloseDownEventParser", "CloseDownTaskSpec"]
