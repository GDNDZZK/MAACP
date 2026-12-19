# SPDX-License-Identifier: AGPL-3.0-only
"""Depot task spec, streaming DepotInfo parser, and RefStore persistence (MCP_SPEC.md §5)."""

from __future__ import annotations

import copy
import json
from collections.abc import Mapping
from functools import lru_cache
from pathlib import Path
from typing import Any, ClassVar

from maacp.core.enums import AsstMsg
from maacp.gamedata.items import ItemIndex
from maacp.tasks.base import (
    EventParser,
    PrepareContext,
    PreparedTask,
    SemanticEvent,
    TaskSpec,
    TaskType,
)
from maacp.util.platform import utc_now_iso

TOP_ITEMS_LIMIT = 10
_SCHEMA_PATH = Path(__file__).resolve().parent / "schemas" / "Depot.json"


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


def decode_depot_data(raw_data: Any) -> dict[str, dict[str, Any]]:
    """Decode MaaCore `DepotInfo.data` (supports double-encoded JSON string or dict).

    Handles:
    - `{"arkplanner": {"items": [{"id", "have", "name"}]}, "lolicon": {"id": count}}`
    - `{"items": [{"id", "have"|"count", "name"}]}` or `{"items": {"id": count}}`
    - Bare `{"30012": 123, ...}` mapping
    Returns `{item_id: {"item_id": str, "name": str, "count": int}}`.
    """
    payload: Any = raw_data
    if isinstance(payload, str):
        text = payload.strip()
        if not text:
            return {}
        try:
            payload = json.loads(text)
        except json.JSONDecodeError:
            return {}

    if not isinstance(payload, Mapping):
        return {}

    items: dict[str, dict[str, Any]] = {}

    def _upsert(item_id: str, count: int, name: str = "") -> None:
        clean_id = item_id.strip()
        if not clean_id:
            return
        existing = items.get(clean_id)
        if existing is None:
            items[clean_id] = {
                "item_id": clean_id,
                "name": name.strip(),
                "count": count,
            }
        else:
            existing["count"] = count
            if name.strip() and not existing["name"]:
                existing["name"] = name.strip()

    # 1. Prefer `arkplanner.items` (includes item names and counts)
    arkplanner = payload.get("arkplanner")
    if isinstance(arkplanner, Mapping) and isinstance(arkplanner.get("items"), list):
        for entry in arkplanner["items"]:
            if not isinstance(entry, Mapping):
                continue
            raw_id = entry.get("id") or entry.get("item_id") or entry.get("itemId")
            if raw_id is None:
                continue
            _upsert(
                str(raw_id),
                _to_int(entry.get("have", entry.get("count", 0))),
                str(entry.get("name") or ""),
            )

    # 2. Merge `lolicon` map if present (fills any IDs not in arkplanner)
    lolicon = payload.get("lolicon")
    if isinstance(lolicon, Mapping):
        for raw_id, raw_cnt in lolicon.items():
            clean_id = str(raw_id).strip()
            if clean_id and clean_id not in items:
                _upsert(clean_id, _to_int(raw_cnt))

    if items:
        return items

    # 3. Direct `items` list or dict
    raw_items = payload.get("items")
    if isinstance(raw_items, list):
        for entry in raw_items:
            if not isinstance(entry, Mapping):
                continue
            raw_id = entry.get("id") or entry.get("item_id") or entry.get("itemId")
            if raw_id is None:
                continue
            _upsert(
                str(raw_id),
                _to_int(entry.get("count", entry.get("have", 0))),
                str(entry.get("name") or ""),
            )
        return items

    if isinstance(raw_items, Mapping):
        for raw_id, raw_val in raw_items.items():
            if isinstance(raw_val, Mapping):
                _upsert(
                    str(raw_id),
                    _to_int(raw_val.get("count", raw_val.get("have", 0))),
                    str(raw_val.get("name") or ""),
                )
            else:
                _upsert(str(raw_id), _to_int(raw_val))
        return items

    # 4. Bare `{item_id: count}` mapping
    if payload and all(
        isinstance(v, (int, float)) and not isinstance(v, bool)
        for v in payload.values()
    ):
        for raw_id, raw_cnt in payload.items():
            _upsert(str(raw_id), _to_int(raw_cnt))

    return items


class DepotEventParser(EventParser):
    """Streaming parser for `SubTaskExtraInfo(what="DepotInfo")` (`done: false -> true`)."""

    def __init__(self) -> None:
        self._items: dict[str, dict[str, Any]] = {}
        self._done: bool = False
        self._chunks_seen: int = 0
        self._depot_ref: str | None = None
        self.handled_last_extra: bool = False

    def feed(self, msg: int, details: dict[str, Any], ts: str) -> list[SemanticEvent]:
        self.handled_last_extra = False
        if msg != int(AsstMsg.SubTaskExtraInfo):
            return []

        what = str(details.get("what") or "")
        if what != "DepotInfo":
            return []

        self.handled_last_extra = True
        inner = details.get("details")
        inner_dict = inner if isinstance(inner, Mapping) else {}

        done = bool(inner_dict.get("done", False))
        self._chunks_seen += 1

        raw_data = inner_dict.get("data")
        if raw_data is None and "items" in inner_dict:
            raw_data = inner_dict
        parsed = decode_depot_data(raw_data)
        if parsed:
            if done:
                # Final snapshot supersedes intermediate partial counts while preserving names
                merged: dict[str, dict[str, Any]] = {}
                for item_id, entry in parsed.items():
                    prev = self._items.get(item_id)
                    name = entry["name"] or (prev["name"] if prev else "")
                    merged[item_id] = {
                        "item_id": item_id,
                        "name": name,
                        "count": entry["count"],
                    }
                self._items = merged
            else:
                for item_id, entry in parsed.items():
                    existing = self._items.get(item_id)
                    if existing is None:
                        self._items[item_id] = dict(entry)
                    else:
                        existing["count"] = entry["count"]
                        if entry["name"] and not existing["name"]:
                            existing["name"] = entry["name"]

        if done:
            self._done = True

        item_kinds = len(self._items)
        text = (
            f"仓库识别完成：共 {item_kinds} 种物品"
            if done
            else f"仓库识别进行中：已识别 {item_kinds} 种物品"
        )
        return [
            SemanticEvent(
                kind="depot.progress",
                text=text,
                data={"done": done, "item_kinds": item_kinds},
                ts=ts,
            )
        ]

    def progress(self) -> dict[str, Any]:
        return {
            "done": self._done,
            "item_kinds": len(self._items),
            "chunks_seen": self._chunks_seen,
        }

    def state(self) -> dict[str, Any]:
        return {
            "done": self._done,
            "items": copy.deepcopy(self._items),
            "depot_ref": self._depot_ref,
        }


class DepotTaskSpec(TaskSpec):
    """`Depot`（仓库识别）TaskSpec."""

    type: ClassVar[TaskType] = "Depot"
    title: ClassVar[str] = "仓库识别"
    long_running: ClassVar[bool] = False
    summary_fields: ClassVar[tuple[str, ...]] = ("depot_ref", "item_kinds", "top")

    def schema(self) -> dict[str, Any]:
        return copy.deepcopy(_load_schema())

    def examples(self) -> list[dict[str, Any]]:
        return [{}]

    def new_parser(self) -> EventParser:
        return DepotEventParser()

    def post_run(
        self,
        parser_state: dict[str, Any],
        common: dict[str, Any],
        prepared: PreparedTask,
        ctx: PrepareContext,
    ) -> dict[str, str] | None:
        """Persist finalized depot snapshot into `RefStore` and return `latest_refs` update."""
        items_map = parser_state.get("items")
        if not isinstance(items_map, dict):
            return None

        # Enrich missing item names from local ItemIndex when available
        if ctx.paths is not None and any(not it.get("name") for it in items_map.values()):
            item_index = ItemIndex.load(ctx.paths)
            for item_id, entry in items_map.items():
                if not entry.get("name"):
                    resolved_name = item_index.get_name(item_id)
                    if resolved_name:
                        entry["name"] = resolved_name

        if ctx.refs is None:
            return None

        is_complete = bool(parser_state.get("done")) or (
            common.get("status") == "succeeded" and len(items_map) > 0
        )
        if not is_complete:
            return None

        ts = str(common.get("ended_at") or utc_now_iso())
        items_counts = {
            item_id: int(entry.get("count", 0))
            for item_id, entry in sorted(items_map.items())
        }
        payload: dict[str, Any] = {
            "device_uuid": ctx.device_uuid,
            "ts": ts,
            "items": items_counts,
        }
        item_names = {
            item_id: str(entry["name"])
            for item_id, entry in sorted(items_map.items())
            if entry.get("name")
        }
        if item_names:
            payload["item_names"] = item_names

        record = ctx.refs.put(
            "depot",
            payload,
            device_uuid=ctx.device_uuid,
            meta={
                "instance_id": ctx.instance_id,
                "item_kinds": len(items_counts),
            },
        )
        parser_state["depot_ref"] = record.ref
        return {"depot_ref": record.ref}

    def summarize(
        self,
        parser_state: dict[str, Any],
        common: dict[str, Any],
    ) -> dict[str, Any]:
        items_map = parser_state.get("items")
        entries: list[dict[str, Any]] = []
        if isinstance(items_map, dict):
            for item_id, raw in items_map.items():
                if not isinstance(raw, Mapping):
                    continue
                entries.append(
                    {
                        "item_id": str(raw.get("item_id") or item_id),
                        "name": str(raw.get("name") or ""),
                        "count": _to_int(raw.get("count", 0)),
                    }
                )
        entries.sort(key=lambda item: (-item["count"], item["item_id"]))
        return {
            "depot_ref": parser_state.get("depot_ref"),
            "item_kinds": len(entries),
            "top": entries[:TOP_ITEMS_LIMIT],
        }


__all__ = ["TOP_ITEMS_LIMIT", "DepotEventParser", "DepotTaskSpec", "decode_depot_data"]
