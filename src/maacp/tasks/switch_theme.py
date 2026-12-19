# SPDX-License-Identifier: AGPL-3.0-only
"""SwitchTheme task specification, event parser, and summary builder (MCP_SPEC.md §5)."""

from __future__ import annotations

import copy
import json
from functools import lru_cache
from pathlib import Path
from typing import Any, ClassVar

from maacp.tasks.base import EventParser, SemanticEvent, TaskSpec, TaskType

_SCHEMA_PATH = Path(__file__).resolve().parent / "schemas" / "SwitchTheme.json"


@lru_cache(maxsize=1)
def _load_schema() -> dict[str, Any]:
    return json.loads(_SCHEMA_PATH.read_text(encoding="utf-8"))


class SwitchThemeEventParser(EventParser):
    """Stateful parser for `SwitchTheme` callbacks."""

    def feed(self, msg: int, details: dict[str, Any], ts: str) -> list[SemanticEvent]:
        return []

    def state(self) -> dict[str, Any]:
        return {}


class SwitchThemeTaskSpec(TaskSpec):
    """`SwitchTheme`（主界面主题）TaskSpec."""

    type: ClassVar[TaskType] = "SwitchTheme"
    title: ClassVar[str] = "主界面主题"
    long_running: ClassVar[bool] = False
    summary_fields: ClassVar[tuple[str, ...]] = ("requested",)

    def schema(self) -> dict[str, Any]:
        return copy.deepcopy(_load_schema())

    def examples(self) -> list[dict[str, Any]]:
        return [{"themes": ["罗德岛", "见行者"]}]

    def new_parser(self) -> EventParser:
        return SwitchThemeEventParser()

    def summarize(
        self,
        parser_state: dict[str, Any],
        common: dict[str, Any],
    ) -> dict[str, Any]:
        raw_params = common.get("params")
        params: dict[str, Any] = raw_params if isinstance(raw_params, dict) else {}
        raw_themes = params.get("themes")
        requested = [str(t) for t in raw_themes] if isinstance(raw_themes, list) else []
        return {"requested": requested}


__all__ = ["SwitchThemeEventParser", "SwitchThemeTaskSpec"]
