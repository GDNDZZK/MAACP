# SPDX-License-Identifier: AGPL-3.0-only
"""Arknights item index and fuzzy lookup (`item_lookup`, MCP_SPEC.md §8)."""

from __future__ import annotations

import json
from collections.abc import Sequence
from dataclasses import dataclass
from difflib import SequenceMatcher
from pathlib import Path
from typing import Any

from maacp.errors import ErrorCode, MaacpError
from maacp.gamedata.battle_data import find_resource_file
from maacp.paths import Paths


@dataclass(frozen=True, slots=True)
class ItemEntry:
    """Normalized item record from MaaResource `item_index.json`."""

    item_id: str
    name: str
    classify_type: str | None = None
    sort_id: int | None = None
    aliases: tuple[str, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "item_id": self.item_id,
            "name": self.name,
        }
        if self.classify_type is not None:
            payload["classify_type"] = self.classify_type
        if self.sort_id is not None:
            payload["sort_id"] = self.sort_id
        return payload


def _parse_int_or_none(value: Any) -> int | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, str) and value.strip().lstrip("-").isdigit():
        return int(value.strip())
    return None


def _parse_aliases(raw: Any) -> tuple[str, ...]:
    if isinstance(raw, str) and raw.strip():
        return (raw.strip(),)
    if isinstance(raw, list):
        return tuple(str(x).strip() for x in raw if isinstance(x, str) and x.strip())
    return ()


def _parse_item_index_payload(payload: Any) -> list[ItemEntry]:
    entries: list[ItemEntry] = []
    if isinstance(payload, dict):
        # Support either `{item_id: {...}}` or `{"items": [...]}`
        if "items" in payload and isinstance(payload["items"], (list, dict)):
            return _parse_item_index_payload(payload["items"])
        for raw_id, raw_val in payload.items():
            item_id = str(raw_id).strip()
            if not item_id:
                continue
            if isinstance(raw_val, str):
                entries.append(ItemEntry(item_id=item_id, name=raw_val.strip()))
            elif isinstance(raw_val, dict):
                name = str(raw_val.get("name") or "").strip()
                if not name:
                    continue
                classify = raw_val.get("classifyType") or raw_val.get("classify_type")
                sort_id = _parse_int_or_none(
                    raw_val.get("sortId")
                    if "sortId" in raw_val
                    else raw_val.get("sort_id")
                )
                aliases = _parse_aliases(
                    raw_val.get("alias") or raw_val.get("aliases")
                )
                entries.append(
                    ItemEntry(
                        item_id=item_id,
                        name=name,
                        classify_type=str(classify) if classify is not None else None,
                        sort_id=sort_id,
                        aliases=aliases,
                    )
                )
    elif isinstance(payload, list):
        for item in payload:
            if not isinstance(item, dict):
                continue
            raw_id = item.get("item_id") or item.get("itemId") or item.get("id")
            name = item.get("name")
            if not raw_id or not isinstance(name, str) or not name.strip():
                continue
            classify = item.get("classifyType") or item.get("classify_type")
            sort_id = _parse_int_or_none(
                item.get("sortId") if "sortId" in item else item.get("sort_id")
            )
            aliases = _parse_aliases(item.get("alias") or item.get("aliases"))
            entries.append(
                ItemEntry(
                    item_id=str(raw_id).strip(),
                    name=name.strip(),
                    classify_type=str(classify) if classify is not None else None,
                    sort_id=sort_id,
                    aliases=aliases,
                )
            )
    return entries


def _score_item(entry: ItemEntry, query_norm: str) -> float:
    """Compute relevance score (0..100) for `entry` against lowercased `query_norm`."""
    id_norm = entry.item_id.casefold()
    name_norm = entry.name.casefold()
    alias_norms = [a.casefold() for a in entry.aliases]

    if query_norm == id_norm:
        return 100.0
    if query_norm == name_norm or query_norm in alias_norms:
        return 95.0
    if name_norm.startswith(query_norm) or any(a.startswith(query_norm) for a in alias_norms):
        return 85.0
    if query_norm in name_norm or any(query_norm in a for a in alias_norms):
        return 75.0
    if query_norm in id_norm:
        return 70.0

    # Ordered subsequence match (e.g., "固岩" -> "固源岩")
    if _is_subsequence(query_norm, name_norm) or any(
        _is_subsequence(query_norm, a) for a in alias_norms
    ):
        return 65.0

    # Fuzzy similarity via SequenceMatcher
    best_ratio = SequenceMatcher(None, query_norm, name_norm).ratio()
    for alias_norm in alias_norms:
        ratio = SequenceMatcher(None, query_norm, alias_norm).ratio()
        if ratio > best_ratio:
            best_ratio = ratio
    if best_ratio >= 0.45:
        return round(best_ratio * 60.0, 2)
    return 0.0


def _is_subsequence(needle: str, haystack: str) -> bool:
    if not needle:
        return False
    it = iter(haystack)
    return all(ch in it for ch in needle)


class ItemIndex:
    """In-memory index of Arknights items for `item_lookup` and depot enrichment."""

    def __init__(self, entries: Sequence[ItemEntry] = ()) -> None:
        self._entries: list[ItemEntry] = list(entries)
        self._by_id: dict[str, ItemEntry] = {e.item_id: e for e in self._entries}

    @classmethod
    def load(
        cls,
        paths: Paths | None = None,
        *,
        resource_dirs: Sequence[Path] | None = None,
    ) -> ItemIndex:
        item_file = find_resource_file(
            ("item_index.json",),
            paths=paths,
            resource_dirs=resource_dirs,
        )
        if item_file is None:
            return cls()
        try:
            payload = json.loads(item_file.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return cls()
        return cls(_parse_item_index_payload(payload))

    def __len__(self) -> int:
        return len(self._entries)

    def get_by_id(self, item_id: str) -> ItemEntry | None:
        return self._by_id.get(item_id.strip())

    def get_name(self, item_id: str) -> str | None:
        entry = self.get_by_id(item_id)
        return entry.name if entry is not None else None

    def all_items(self) -> list[dict[str, Any]]:
        ordered = sorted(
            self._entries,
            key=lambda e: (e.sort_id if e.sort_id is not None else 10**9, e.item_id),
        )
        return [e.to_dict() for e in ordered]

    def lookup(self, query: str, *, limit: int = 20) -> dict[str, Any]:
        """Look up items by ID, name, or alias with fuzzy matching (MCP_SPEC.md §8)."""
        if limit < 1:
            raise MaacpError(
                ErrorCode.SCHEMA_INVALID,
                "limit must be >= 1",
                details={"limit": limit},
            )
        clean_query = query.strip()
        if not clean_query:
            ordered = sorted(
                self._entries,
                key=lambda e: (e.sort_id if e.sort_id is not None else 10**9, e.item_id),
            )
            return {"ok": True, "items": [e.to_dict() for e in ordered[:limit]]}

        q_norm = clean_query.casefold()
        scored: list[tuple[float, int, str, ItemEntry]] = []
        for entry in self._entries:
            score = _score_item(entry, q_norm)
            if score > 0:
                sort_key = entry.sort_id if entry.sort_id is not None else 10**9
                scored.append((score, sort_key, entry.item_id, entry))

        scored.sort(key=lambda row: (-row[0], row[1], row[2]))
        return {
            "ok": True,
            "items": [row[3].to_dict() for row in scored[:limit]],
        }


def item_lookup(
    query: str,
    *,
    limit: int = 20,
    paths: Paths | None = None,
    resource_dirs: Sequence[Path] | None = None,
) -> dict[str, Any]:
    """Functional entry point for `item_lookup`."""
    index = ItemIndex.load(paths=paths, resource_dirs=resource_dirs)
    return index.lookup(query, limit=limit)


__all__ = [
    "ItemEntry",
    "ItemIndex",
    "item_lookup",
]
