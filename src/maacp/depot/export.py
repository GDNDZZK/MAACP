# SPDX-License-Identifier: AGPL-3.0-only
"""Multi-format depot exporter (`depot_export`, MCP_SPEC.md §8).

Supports `arkplanner`, `lolicon`, `penguin`, `raw`, `json`, and `csv` formats,
reading from `RefStore` (including `latest` and `latest:<instance_id>`).
"""

from __future__ import annotations

import csv
import io
import json
from collections.abc import Callable
from pathlib import Path
from typing import Any

from maacp.errors import ErrorCode, MaacpError
from maacp.gamedata.items import ItemIndex
from maacp.paths import Paths
from maacp.store.refs import RefRecord, RefStore
from maacp.util.atomic import atomic_write_text

SUPPORTED_DEPOT_FORMATS: frozenset[str] = frozenset(
    {"arkplanner", "lolicon", "penguin", "raw", "json", "csv"}
)
VALID_OUTPUT_MODES: frozenset[str] = frozenset({"inline", "file"})
INLINE_MAX_BYTES = 200 * 1024  # 200 KB auto-spill to file (MCP_SPEC.md §8)


def _normalize_depot_items(
    payload: Any,
    item_index: ItemIndex | None = None,
) -> tuple[str | None, str | None, list[dict[str, Any]]]:
    """Normalize a stored depot payload into `(device_uuid, ts, [{id, name, count}])`."""
    device_uuid: str | None = None
    ts: str | None = None
    raw_items: Any = None

    if isinstance(payload, dict):
        raw_uuid = payload.get("device_uuid")
        device_uuid = str(raw_uuid) if raw_uuid is not None else None
        raw_ts = payload.get("ts")
        ts = str(raw_ts) if raw_ts is not None else None

        if "items" in payload:
            raw_items = payload["items"]
        elif "arkplanner" in payload and isinstance(payload["arkplanner"], dict):
            raw_items = payload["arkplanner"].get("items")
        elif "data" in payload:
            nested = payload["data"]
            if isinstance(nested, str):
                try:
                    nested = json.loads(nested)
                except json.JSONDecodeError:
                    nested = None
            if isinstance(nested, dict):
                raw_items = nested.get("items", nested)
        else:
            # Bare {item_id: count} mapping
            if all(
                isinstance(v, (int, float)) and not isinstance(v, bool)
                for v in payload.values()
            ):
                raw_items = payload

    entries: list[dict[str, Any]] = []
    if isinstance(raw_items, dict):
        for raw_id, raw_val in raw_items.items():
            item_id = str(raw_id).strip()
            if not item_id:
                continue
            if isinstance(raw_val, dict):
                count_raw = raw_val.get("count", raw_val.get("have", 0))
                name_raw = raw_val.get("name")
            else:
                count_raw = raw_val
                name_raw = None
            count = (
                int(count_raw)
                if isinstance(count_raw, (int, float)) and not isinstance(count_raw, bool)
                else 0
            )
            name = (
                str(name_raw).strip()
                if isinstance(name_raw, str) and name_raw.strip()
                else (item_index.get_name(item_id) if item_index is not None else None) or ""
            )
            entries.append({"id": item_id, "name": name, "count": count})
    elif isinstance(raw_items, list):
        for item in raw_items:
            if not isinstance(item, dict):
                continue
            raw_id = item.get("id") or item.get("item_id") or item.get("itemId")
            if raw_id is None:
                continue
            item_id = str(raw_id).strip()
            if not item_id:
                continue
            count_raw = item.get("count", item.get("have", 0))
            count = (
                int(count_raw)
                if isinstance(count_raw, (int, float)) and not isinstance(count_raw, bool)
                else 0
            )
            name_raw = item.get("name")
            name = (
                str(name_raw).strip()
                if isinstance(name_raw, str) and name_raw.strip()
                else (item_index.get_name(item_id) if item_index is not None else None) or ""
            )
            entries.append({"id": item_id, "name": name, "count": count})

    entries.sort(key=lambda e: e["id"])
    return device_uuid, ts, entries


def format_depot_payload(
    fmt: str,
    *,
    device_uuid: str | None,
    ts: str | None,
    items: list[dict[str, Any]],
) -> tuple[Any, str, str]:
    """Render normalized depot items into `(content_obj_or_str, serialized_text, file_ext)`.

    Supported formats:
    - `arkplanner`: `{"@type": "@penguin-statistics/depot", "items": [{"id", "have", "name"}]}`
    - `penguin`:    `{"@type": "@penguin-statistics/depot", "items": [{"id", "have", "name"}]}`
    - `lolicon`:    `{"30012": 123, ...}`
    - `raw`:        `{"device_uuid", "ts", "items": {"30012": 123, ...}}`
    - `json`:       `{"device_uuid", "ts", "items": [{"id", "name", "count"}]}`
    - `csv`:        `item_id,name,count\\n...`
    """
    if fmt in {"arkplanner", "penguin"}:
        obj: Any = {
            "@type": "@penguin-statistics/depot",
            "items": [
                {"id": it["id"], "have": it["count"], "name": it["name"]}
                for it in items
            ],
        }
        return obj, json.dumps(obj, ensure_ascii=False, indent=2) + "\n", "json"

    if fmt == "lolicon":
        obj = {it["id"]: it["count"] for it in items}
        return obj, json.dumps(obj, ensure_ascii=False, indent=2) + "\n", "json"

    if fmt == "raw":
        obj = {
            "device_uuid": device_uuid,
            "ts": ts,
            "items": {it["id"]: it["count"] for it in items},
        }
        return obj, json.dumps(obj, ensure_ascii=False, indent=2) + "\n", "json"

    if fmt == "json":
        obj = {
            "device_uuid": device_uuid,
            "ts": ts,
            "items": [
                {"id": it["id"], "name": it["name"], "count": it["count"]}
                for it in items
            ],
        }
        return obj, json.dumps(obj, ensure_ascii=False, indent=2) + "\n", "json"

    if fmt == "csv":
        buf = io.StringIO()
        writer = csv.writer(buf, lineterminator="\n")
        writer.writerow(["item_id", "name", "count"])
        for it in items:
            writer.writerow([it["id"], it["name"], it["count"]])
        csv_text = buf.getvalue()
        return csv_text, csv_text, "csv"

    raise MaacpError(
        ErrorCode.SCHEMA_INVALID,
        f"Unsupported depot export format: {fmt!r}",
        details={"format": fmt, "supported": sorted(SUPPORTED_DEPOT_FORMATS)},
    )


class DepotExporter:
    """Service implementing `DepotServiceProtocol` for `depot_export`."""

    def __init__(
        self,
        refs: RefStore,
        *,
        paths: Paths | None = None,
        item_index: ItemIndex | None = None,
        instance_uuid_resolver: Callable[[str], str | None] | None = None,
        inline_max_bytes: int = INLINE_MAX_BYTES,
    ) -> None:
        self._refs = refs
        self._paths = paths
        self._item_index = item_index
        self._instance_uuid_resolver = instance_uuid_resolver
        self._inline_max_bytes = inline_max_bytes

    def _get_item_index(self) -> ItemIndex:
        if self._item_index is not None:
            return self._item_index
        return ItemIndex.load(self._paths)

    def resolve_ref(
        self,
        depot_ref: str,
        *,
        device_uuid: str | None = None,
    ) -> tuple[RefRecord, Any]:
        """Resolve `depot_ref` (`depot_...`, `latest`, or `latest:<instance_id>`) to a ref."""
        clean = depot_ref.strip()
        if not clean:
            raise MaacpError(
                ErrorCode.SCHEMA_INVALID,
                "depot_ref must not be empty",
            )

        if clean == "latest":
            latest = self._refs.get_latest("depot", device_uuid=device_uuid)
            if latest is None:
                raise MaacpError(
                    ErrorCode.REF_NOT_FOUND,
                    "No depot snapshot found in reference store",
                    details={"depot_ref": depot_ref, "device_uuid": device_uuid},
                    hint="先运行 Depot 任务采集仓库快照",
                )
            return latest

        if clean.startswith("latest:"):
            target = clean.split(":", 1)[1].strip()
            if not target:
                raise MaacpError(
                    ErrorCode.SCHEMA_INVALID,
                    f"Invalid depot_ref: {depot_ref!r}",
                    details={"depot_ref": depot_ref},
                )
            resolved_uuid = (
                self._instance_uuid_resolver(target)
                if self._instance_uuid_resolver is not None
                else None
            )
            if resolved_uuid:
                latest = self._refs.get_latest("depot", device_uuid=resolved_uuid)
                if latest is not None:
                    return latest

            # Fallback: match device_uuid directly or meta.instance_id
            latest_by_uuid = self._refs.get_latest("depot", device_uuid=target)
            if latest_by_uuid is not None:
                return latest_by_uuid

            for rec in self._refs.list(kind="depot", limit=100):
                if rec.meta.get("instance_id") == target:
                    return self._refs.get(rec.ref)

            raise MaacpError(
                ErrorCode.REF_NOT_FOUND,
                f"No depot snapshot found for {depot_ref!r}",
                details={"depot_ref": depot_ref, "target": target},
                hint="先在该实例上运行 Depot 任务采集仓库快照",
            )

        record, payload = self._refs.get(clean)
        if record.kind != "depot":
            raise MaacpError(
                ErrorCode.REF_NOT_FOUND,
                f"Reference {clean} is kind '{record.kind}', expected 'depot'",
                details={"depot_ref": clean, "kind": record.kind},
            )
        return record, payload

    def export(
        self,
        depot_ref: str,
        *,
        fmt: str,
        output: str = "inline",
        device_uuid: str | None = None,
    ) -> dict[str, Any]:
        """Export a depot snapshot in the requested format (MCP_SPEC.md §8)."""
        fmt_norm = fmt.strip().lower()
        if fmt_norm not in SUPPORTED_DEPOT_FORMATS:
            raise MaacpError(
                ErrorCode.SCHEMA_INVALID,
                f"Unsupported depot export format: {fmt!r}",
                details={"format": fmt, "supported": sorted(SUPPORTED_DEPOT_FORMATS)},
            )
        output_norm = output.strip().lower()
        if output_norm not in VALID_OUTPUT_MODES:
            raise MaacpError(
                ErrorCode.SCHEMA_INVALID,
                f"Unsupported output mode: {output!r}",
                details={"output": output, "supported": sorted(VALID_OUTPUT_MODES)},
            )

        record, payload = self.resolve_ref(depot_ref, device_uuid=device_uuid)
        item_index = self._get_item_index()
        snap_uuid, snap_ts, items = _normalize_depot_items(payload, item_index=item_index)
        effective_uuid = snap_uuid or record.device_uuid
        effective_ts = snap_ts or record.created_at

        content, serialized_text, ext = format_depot_payload(
            fmt_norm,
            device_uuid=effective_uuid,
            ts=effective_ts,
            items=items,
        )

        encoded_size = len(serialized_text.encode("utf-8"))
        must_write_file = output_norm == "file" or encoded_size > self._inline_max_bytes

        if must_write_file:
            exports_dir = (
                self._paths.exports_dir
                if self._paths is not None
                else Path.cwd() / "exports"
            )
            out_path = exports_dir / f"{record.ref}_{fmt_norm}.{ext}"
            atomic_write_text(out_path, serialized_text)
            return {
                "ok": True,
                "format": fmt_norm,
                "depot_ref": record.ref,
                "path": str(out_path),
                "item_kinds": len(items),
            }

        return {
            "ok": True,
            "format": fmt_norm,
            "depot_ref": record.ref,
            "content": content,
            "item_kinds": len(items),
        }


def export_depot(
    refs: RefStore,
    depot_ref: str,
    *,
    fmt: str,
    output: str = "inline",
    paths: Paths | None = None,
    item_index: ItemIndex | None = None,
) -> dict[str, Any]:
    """Convenience functional entry point for `depot_export`."""
    exporter = DepotExporter(refs, paths=paths, item_index=item_index)
    return exporter.export(depot_ref, fmt=fmt, output=output)


__all__ = [
    "INLINE_MAX_BYTES",
    "SUPPORTED_DEPOT_FORMATS",
    "VALID_OUTPUT_MODES",
    "DepotExporter",
    "export_depot",
    "format_depot_payload",
]
