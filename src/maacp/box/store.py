# SPDX-License-Identifier: AGPL-3.0-only
"""Operator Box snapshot storage, `latest` resolution, and query filtering (`box_query`).

Strictly aligned with MCP_SPEC.md §8 (`box_query`) and ARCHITECTURE.md §9.
"""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

from maacp.errors import ErrorCode, MaacpError
from maacp.store.refs import RefRecord, RefStore
from maacp.util.platform import format_iso_utc, utc_now


def _to_int(val: Any, default: int = 0) -> int:
    if isinstance(val, bool):
        return default
    if isinstance(val, int):
        return val
    if isinstance(val, str) and val.strip().lstrip("-").isdigit():
        return int(val.strip())
    return default


def normalize_operator_record(raw: dict[str, Any], *, default_own: bool = False) -> dict[str, Any]:
    """Normalize a single operator snapshot dict into canonical Box fields."""
    op_id = str(raw.get("id") or raw.get("char_id") or raw.get("charId") or "").strip()
    name = str(raw.get("name") or "").strip()
    rarity = _to_int(raw.get("rarity"), default=0)
    own = bool(raw.get("own", raw.get("owned", default_own)))
    elite = _to_int(raw.get("elite"), default=0) if own else 0
    level = _to_int(raw.get("level"), default=1) if own else 0
    potential = _to_int(raw.get("potential"), default=1 if own else 0) if own else 0
    return {
        "id": op_id,
        "name": name,
        "rarity": rarity,
        "own": own,
        "elite": elite,
        "level": level,
        "potential": potential,
    }


def extract_merged_box_operators(payload: dict[str, Any]) -> list[dict[str, Any]]:
    """Merge `all_opers` and `own_opers` from a Box snapshot into a unified operator list.

    In MaaCore `OperBoxInfo`, `all_opers` may list all operators with `{id, name, own, rarity}`
    while `own_opers` adds `{elite, level, potential}` for owned operators. Merging both ensures
    complete data for owned and unowned queries alike.
    """
    by_key: dict[str, dict[str, Any]] = {}
    name_to_key: dict[str, str] = {}

    raw_all = payload.get("all_opers")
    if isinstance(raw_all, list):
        for item in raw_all:
            if not isinstance(item, dict):
                continue
            norm = normalize_operator_record(item, default_own=False)
            key = norm["id"] or norm["name"]
            if not key:
                continue
            by_key[key] = norm
            if norm["name"]:
                name_to_key[norm["name"]] = key

    raw_own = payload.get("own_opers")
    if isinstance(raw_own, list):
        for item in raw_own:
            if not isinstance(item, dict):
                continue
            norm = normalize_operator_record(item, default_own=True)
            norm["own"] = True
            key = norm["id"] or name_to_key.get(norm["name"]) or norm["name"]
            if not key:
                continue
            existing = by_key.get(key)
            if existing is not None:
                merged = dict(existing)
                merged["own"] = True
                if norm["id"] and not merged["id"]:
                    merged["id"] = norm["id"]
                if norm["name"] and not merged["name"]:
                    merged["name"] = norm["name"]
                if norm["rarity"]:
                    merged["rarity"] = norm["rarity"]
                merged["elite"] = norm["elite"]
                merged["level"] = norm["level"]
                merged["potential"] = norm["potential"]
                by_key[key] = merged
            else:
                by_key[key] = norm
                if norm["name"]:
                    name_to_key[norm["name"]] = key

    return list(by_key.values())


class BoxStore:
    """Box snapshot store backed by `RefStore` with `latest` resolution and querying."""

    def __init__(
        self,
        refs: RefStore,
        *,
        instance_uuid_resolver: Callable[[str], str | None] | None = None,
    ) -> None:
        self._refs = refs
        self._instance_uuid_resolver = instance_uuid_resolver

    @property
    def refs(self) -> RefStore:
        return self._refs

    def save(
        self,
        *,
        all_opers: list[dict[str, Any]] | None = None,
        own_opers: list[dict[str, Any]] | None = None,
        device_uuid: str | None = None,
        instance_id: str | None = None,
        ts: str | None = None,
        meta: dict[str, Any] | None = None,
    ) -> RefRecord:
        """Persist a Box snapshot in `RefStore` under kind `box`."""
        effective_ts = ts or format_iso_utc(utc_now())
        payload: dict[str, Any] = {
            "device_uuid": device_uuid,
            "ts": effective_ts,
            "all_opers": list(all_opers or []),
            "own_opers": list(own_opers or []),
        }
        record_meta = dict(meta) if meta else {}
        if instance_id is not None:
            record_meta["instance_id"] = instance_id
        merged = extract_merged_box_operators(payload)
        record_meta["total"] = len(merged)
        record_meta["owned"] = sum(1 for op in merged if op["own"])
        return self._refs.put(
            "box",
            payload,
            device_uuid=device_uuid,
            meta=record_meta,
        )

    def resolve_ref(
        self,
        box_ref: str,
        *,
        device_uuid: str | None = None,
    ) -> str:
        """Resolve `box_ref` (`box_...`, `latest`, or `latest:<instance_id>`) to a ref ID."""
        clean = box_ref.strip()
        if not clean:
            raise MaacpError(ErrorCode.SCHEMA_INVALID, "box_ref must not be empty")

        if clean == "latest":
            latest = self._refs.get_latest("box", device_uuid=device_uuid)
            if latest is None:
                raise MaacpError(
                    ErrorCode.REF_NOT_FOUND,
                    "No Box snapshot found in reference store",
                    details={"box_ref": box_ref, "device_uuid": device_uuid},
                    hint="先运行 OperBox 任务采集干员 Box 快照",
                )
            return latest[0].ref

        if clean.startswith("latest:"):
            target = clean.split(":", 1)[1].strip()
            if not target:
                raise MaacpError(
                    ErrorCode.SCHEMA_INVALID,
                    f"Invalid box_ref: {box_ref!r}",
                    details={"box_ref": box_ref},
                )
            resolved_uuid = (
                self._instance_uuid_resolver(target)
                if self._instance_uuid_resolver is not None
                else None
            )
            if resolved_uuid:
                latest = self._refs.get_latest("box", device_uuid=resolved_uuid)
                if latest is not None:
                    return latest[0].ref

            latest_by_uuid = self._refs.get_latest("box", device_uuid=target)
            if latest_by_uuid is not None:
                return latest_by_uuid[0].ref

            for rec in self._refs.list(kind="box", limit=100):
                if rec.meta.get("instance_id") == target:
                    return rec.ref

            raise MaacpError(
                ErrorCode.REF_NOT_FOUND,
                f"No Box snapshot found for {box_ref!r}",
                details={"box_ref": box_ref, "target": target},
                hint="先在该实例上运行 OperBox 任务采集干员 Box 快照",
            )

        record = self._refs.get_record(clean)
        if record.kind != "box":
            raise MaacpError(
                ErrorCode.REF_NOT_FOUND,
                f"Reference {clean} is kind '{record.kind}', expected 'box'",
                details={"box_ref": clean, "kind": record.kind},
            )
        return record.ref

    def load(
        self,
        box_ref: str = "latest",
        *,
        device_uuid: str | None = None,
    ) -> tuple[RefRecord, dict[str, Any]]:
        """Resolve `box_ref` and load `(RefRecord, payload)`."""
        concrete_ref = self.resolve_ref(box_ref, device_uuid=device_uuid)
        record, payload = self._refs.get(concrete_ref)
        if not isinstance(payload, dict):
            raise MaacpError(
                ErrorCode.INTERNAL,
                f"Corrupted Box payload for {concrete_ref}",
                details={"box_ref": concrete_ref},
            )
        return record, payload

    def query(
        self,
        *,
        box_ref: str = "latest",
        names: list[str] | None = None,
        rarity: list[int] | None = None,
        min_elite: int | None = None,
        owned: bool | None = True,
        limit: int = 50,
        offset: int = 0,
        device_uuid: str | None = None,
    ) -> dict[str, Any]:
        """Query operators in a stored Box snapshot with filtering & pagination (MCP_SPEC.md §8)."""
        if limit < 1:
            raise MaacpError(
                ErrorCode.SCHEMA_INVALID,
                "limit must be >= 1",
                details={"limit": limit},
            )
        if offset < 0:
            raise MaacpError(
                ErrorCode.SCHEMA_INVALID,
                "offset must be >= 0",
                details={"offset": offset},
            )

        record, payload = self.load(box_ref, device_uuid=device_uuid)
        operators = extract_merged_box_operators(payload)

        name_filter: set[str] | None = (
            {n.strip().casefold() for n in names if isinstance(n, str) and n.strip()}
            if names is not None
            else None
        )
        rarity_filter: set[int] | None = set(rarity) if rarity is not None else None

        filtered: list[dict[str, Any]] = []
        for op in operators:
            if owned is not None and op["own"] is not owned:
                continue
            if name_filter is not None and (
                op["name"].casefold() not in name_filter
                and op["id"].casefold() not in name_filter
            ):
                continue
            if rarity_filter is not None and op["rarity"] not in rarity_filter:
                continue
            if min_elite is not None and op["elite"] < min_elite:
                continue
            filtered.append(op)

        filtered.sort(
            key=lambda o: (-o["rarity"], -o["elite"], -o["level"], o["name"], o["id"])
        )

        total = len(filtered)
        page = filtered[offset : offset + limit]
        return {
            "ok": True,
            "box_ref": record.ref,
            "ts": payload.get("ts") or record.created_at,
            "total": total,
            "items": page,
        }


__all__ = [
    "BoxStore",
    "extract_merged_box_operators",
    "normalize_operator_record",
]
