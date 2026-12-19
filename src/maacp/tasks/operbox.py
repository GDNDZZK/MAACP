# SPDX-License-Identifier: AGPL-3.0-only
"""OperBox task spec, streaming OperBoxInfo parser, and BoxStore persistence (MCP_SPEC.md §5)."""

from __future__ import annotations

import copy
import json
from collections.abc import Mapping
from functools import lru_cache
from pathlib import Path
from typing import Any, ClassVar

from maacp.box.store import BoxStore, extract_merged_box_operators
from maacp.core.enums import AsstMsg
from maacp.tasks.base import (
    EventParser,
    PrepareContext,
    PreparedTask,
    SemanticEvent,
    TaskSpec,
    TaskType,
)
from maacp.util.platform import utc_now_iso

_SCHEMA_PATH = Path(__file__).resolve().parent / "schemas" / "OperBox.json"


@lru_cache(maxsize=1)
def _load_schema() -> dict[str, Any]:
    return json.loads(_SCHEMA_PATH.read_text(encoding="utf-8"))


def _extract_oper_lists(
    inner: Mapping[str, Any],
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    source: Mapping[str, Any] = inner
    raw_data = inner.get("data")
    if isinstance(raw_data, str) and raw_data.strip():
        try:
            decoded = json.loads(raw_data)
            if isinstance(decoded, Mapping):
                source = decoded
        except json.JSONDecodeError:
            pass
    elif isinstance(raw_data, Mapping):
        source = raw_data

    raw_all = source.get("all_opers")
    raw_own = source.get("own_opers")
    all_opers = (
        [dict(op) for op in raw_all if isinstance(op, Mapping)]
        if isinstance(raw_all, list)
        else []
    )
    own_opers = (
        [dict(op) for op in raw_own if isinstance(op, Mapping)]
        if isinstance(raw_own, list)
        else []
    )
    return all_opers, own_opers


def _merge_oper_list(
    existing: dict[str, dict[str, Any]],
    incoming: list[dict[str, Any]],
) -> None:
    for item in incoming:
        key = str(item.get("id") or item.get("char_id") or item.get("name") or "").strip()
        if not key:
            continue
        prev = existing.get(key)
        if prev is None:
            existing[key] = dict(item)
        else:
            merged = dict(prev)
            merged.update(item)
            existing[key] = merged


class OperBoxEventParser(EventParser):
    """Streaming parser for `SubTaskExtraInfo(what="OperBoxInfo")` (`done: false -> true`)."""

    def __init__(self) -> None:
        self._all_by_key: dict[str, dict[str, Any]] = {}
        self._own_by_key: dict[str, dict[str, Any]] = {}
        self._done: bool = False
        self._chunks_seen: int = 0
        self._box_ref: str | None = None
        self.handled_last_extra: bool = False

    def feed(self, msg: int, details: dict[str, Any], ts: str) -> list[SemanticEvent]:
        self.handled_last_extra = False
        if msg != int(AsstMsg.SubTaskExtraInfo):
            return []

        what = str(details.get("what") or "")
        if what != "OperBoxInfo":
            return []

        self.handled_last_extra = True
        inner = details.get("details")
        inner_dict = inner if isinstance(inner, Mapping) else {}
        done = bool(inner_dict.get("done", False))
        self._chunks_seen += 1

        all_opers, own_opers = _extract_oper_lists(inner_dict)
        if done and (all_opers or own_opers):
            # Final snapshot carries complete operator lists
            if all_opers:
                self._all_by_key.clear()
                _merge_oper_list(self._all_by_key, all_opers)
            if own_opers:
                self._own_by_key.clear()
                _merge_oper_list(self._own_by_key, own_opers)
        else:
            _merge_oper_list(self._all_by_key, all_opers)
            _merge_oper_list(self._own_by_key, own_opers)

        if done:
            self._done = True

        merged = extract_merged_box_operators(
            {
                "all_opers": list(self._all_by_key.values()),
                "own_opers": list(self._own_by_key.values()),
            }
        )
        owned_count = sum(1 for op in merged if op["own"])
        total_count = len(merged)

        text = (
            f"干员 Box 识别完成：已持有 {owned_count}/{total_count}"
            if done
            else f"干员 Box 识别进行中：已识别 {owned_count}/{total_count}"
        )
        return [
            SemanticEvent(
                kind="operbox.progress",
                text=text,
                data={"done": done, "owned": owned_count, "total": total_count},
                ts=ts,
            )
        ]

    def progress(self) -> dict[str, Any]:
        merged = extract_merged_box_operators(
            {
                "all_opers": list(self._all_by_key.values()),
                "own_opers": list(self._own_by_key.values()),
            }
        )
        return {
            "done": self._done,
            "owned": sum(1 for op in merged if op["own"]),
            "total": len(merged),
            "chunks_seen": self._chunks_seen,
        }

    def state(self) -> dict[str, Any]:
        return {
            "done": self._done,
            "all_opers": copy.deepcopy(list(self._all_by_key.values())),
            "own_opers": copy.deepcopy(list(self._own_by_key.values())),
            "box_ref": self._box_ref,
        }


class OperBoxTaskSpec(TaskSpec):
    """`OperBox`（干员识别）TaskSpec."""

    type: ClassVar[TaskType] = "OperBox"
    title: ClassVar[str] = "干员识别"
    long_running: ClassVar[bool] = False
    summary_fields: ClassVar[tuple[str, ...]] = (
        "box_ref",
        "owned",
        "total",
        "by_rarity",
        "elite2",
        "max_potential",
    )

    def schema(self) -> dict[str, Any]:
        return copy.deepcopy(_load_schema())

    def examples(self) -> list[dict[str, Any]]:
        return [{}]

    def new_parser(self) -> EventParser:
        return OperBoxEventParser()

    def post_run(
        self,
        parser_state: dict[str, Any],
        common: dict[str, Any],
        prepared: PreparedTask,
        ctx: PrepareContext,
    ) -> dict[str, str] | None:
        """Persist finalized OperBox snapshot via `BoxStore` and return `latest_refs` update."""
        if ctx.refs is None:
            return None

        all_opers = parser_state.get("all_opers")
        own_opers = parser_state.get("own_opers")
        all_list = all_opers if isinstance(all_opers, list) else []
        own_list = own_opers if isinstance(own_opers, list) else []

        is_complete = bool(parser_state.get("done")) or (
            common.get("status") == "succeeded" and (len(all_list) > 0 or len(own_list) > 0)
        )
        if not is_complete:
            return None

        store = BoxStore(ctx.refs)
        record = store.save(
            all_opers=all_list,
            own_opers=own_list,
            device_uuid=ctx.device_uuid,
            instance_id=ctx.instance_id,
            ts=str(common.get("ended_at") or utc_now_iso()),
        )
        parser_state["box_ref"] = record.ref
        return {"box_ref": record.ref}

    def summarize(
        self,
        parser_state: dict[str, Any],
        common: dict[str, Any],
    ) -> dict[str, Any]:
        all_opers = parser_state.get("all_opers")
        own_opers = parser_state.get("own_opers")
        merged = extract_merged_box_operators(
            {
                "all_opers": all_opers if isinstance(all_opers, list) else [],
                "own_opers": own_opers if isinstance(own_opers, list) else [],
            }
        )

        owned_opers = [op for op in merged if op["own"]]
        rarity_counts: dict[int, int] = {}
        elite2 = 0
        max_potential = 0
        for op in owned_opers:
            rarity = int(op.get("rarity", 0))
            if rarity > 0:
                rarity_counts[rarity] = rarity_counts.get(rarity, 0) + 1
            if int(op.get("elite", 0)) >= 2:
                elite2 += 1
            if int(op.get("potential", 0)) >= 6:
                max_potential += 1

        by_rarity = {str(r): rarity_counts[r] for r in sorted(rarity_counts, reverse=True)}
        return {
            "box_ref": parser_state.get("box_ref"),
            "owned": len(owned_opers),
            "total": len(merged),
            "by_rarity": by_rarity,
            "elite2": elite2,
            "max_potential": max_potential,
        }


__all__ = ["OperBoxEventParser", "OperBoxTaskSpec"]
