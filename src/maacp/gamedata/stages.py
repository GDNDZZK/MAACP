# SPDX-License-Identifier: AGPL-3.0-only
"""Stage catalog merging local `stages.json`, `StageActivityV2.json`, and weekday schedule.

Strictly aligned with MCP_SPEC.md §8 (`stage_catalog`) and ARCHITECTURE.md §7.3.
"""

from __future__ import annotations

import json
from collections.abc import Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from maacp.errors import ErrorCode, MaacpError
from maacp.gamedata.battle_data import find_resource_file
from maacp.gamedata.weekday import (
    builtin_resource_stages,
    extract_resource_series,
    get_open_days,
    is_resource_stage_open,
    server_now,
)
from maacp.paths import Paths
from maacp.util.platform import format_iso_utc, parse_iso_utc


def _parse_activity_time(raw: Any) -> datetime | None:
    """Parse an activity timestamp (ISO string or Unix seconds/ms) into UTC datetime."""
    if raw is None:
        return None
    if isinstance(raw, (int, float)) and not isinstance(raw, bool):
        ts = float(raw)
        if ts > 1e12:  # milliseconds
            ts /= 1000.0
        return datetime.fromtimestamp(ts, tz=UTC)
    if isinstance(raw, str):
        text = raw.strip()
        if not text:
            return None
        # Handle "YYYY/MM/DD HH:MM:SS" or "YYYY-MM-DD HH:MM:SS"
        normalized = text.replace("/", "-")
        try:
            return parse_iso_utc(normalized)
        except ValueError:
            return None
    return None


def _get_ci(mapping: dict[str, Any], *keys: str) -> Any:
    """Case-insensitive key lookup with explicit priority order."""
    for key in keys:
        if key in mapping:
            return mapping[key]
    lower_map = {k.casefold(): v for k, v in mapping.items()}
    for key in keys:
        lk = key.casefold()
        if lk in lower_map:
            return lower_map[lk]
    return None


def _select_server_activity_section(
    raw_activity: Any,
    client_type: str,
) -> dict[str, Any]:
    """Select the server-specific section from `StageActivityV2.json`."""
    if not isinstance(raw_activity, dict):
        return {}

    # Direct server key match (case-insensitive)
    direct = _get_ci(raw_activity, client_type)
    if isinstance(direct, dict):
        return direct

    # Bilibili shares Official schedule if not listed separately
    if client_type.casefold() in {"bilibili", "cn"}:
        official = _get_ci(raw_activity, "Official")
        if isinstance(official, dict):
            return official

    # Flat structure without server nesting
    if any(
        _get_ci(raw_activity, k) is not None
        for k in ("sideStoryStage", "resourceCollection", "activities")
    ):
        return raw_activity

    return {}


def _is_resource_collection_active(
    section: dict[str, Any],
    now_utc: datetime,
) -> bool:
    """Check if any `resourceCollection` all-open window is active at `now_utc`."""
    windows = _get_ci(section, "resourceCollection", "resource_collection")
    if isinstance(windows, dict):
        windows = [windows]
    if not isinstance(windows, list):
        return False

    for window in windows:
        if not isinstance(window, dict):
            continue
        start = _parse_activity_time(
            _get_ci(window, "UtcStartTime", "StartTime", "start", "start_time")
        )
        end = _parse_activity_time(
            _get_ci(window, "UtcExpireTime", "EndTime", "ExpireTime", "end", "end_time")
        )
        if start is not None and end is not None and start <= now_utc < end:
            return True
    return False


def _parse_activity_stages(
    section: dict[str, Any],
    now_utc: datetime,
) -> list[dict[str, Any]]:
    """Extract side-story / event stages from `StageActivityV2.json` server section."""
    raw_entries = _get_ci(section, "sideStoryStage", "side_story_stage", "activities")
    if not isinstance(raw_entries, list):
        return []

    results: list[dict[str, Any]] = []
    for entry in raw_entries:
        if not isinstance(entry, dict):
            continue
        activity_name = str(
            _get_ci(entry, "Activity", "ActivityName", "Name", "Display", "Title") or ""
        ).strip()
        start = _parse_activity_time(
            _get_ci(entry, "UtcStartTime", "StartTime", "start", "start_time")
        )
        end = _parse_activity_time(
            _get_ci(entry, "UtcExpireTime", "EndTime", "ExpireTime", "end", "end_time")
        )

        open_now = True
        if start is not None and end is not None:
            open_now = start <= now_utc < end
        elif start is not None:
            open_now = now_utc >= start
        elif end is not None:
            open_now = now_utc < end

        activity_meta: dict[str, Any] = {"name": activity_name or "活动关卡"}
        if start is not None:
            activity_meta["start"] = format_iso_utc(start)
        if end is not None:
            activity_meta["end"] = format_iso_utc(end)

        # Nested stages array or flat single-stage entry
        nested_stages = _get_ci(entry, "Stages", "stages")
        stage_objs = nested_stages if isinstance(nested_stages, list) else [entry]

        for st in stage_objs:
            if not isinstance(st, dict):
                continue
            value = str(
                _get_ci(st, "Value", "FightStageValue", "Code", "StageCode", "StageId") or ""
            ).strip()
            code = str(
                _get_ci(st, "Code", "StageCode", "Display", "Value") or value
            ).strip()
            if not code and not value:
                continue
            stage_id = str(
                _get_ci(st, "StageId", "stage_id", "Id") or value or code
            ).strip()
            stage_name = str(
                _get_ci(st, "StageName", "Name", "Display") or activity_name or code
            ).strip()
            drop_hint = _get_ci(st, "Drop", "DropHint", "drop_hint", "Drops")
            if isinstance(drop_hint, list):
                drop_hint_str: str | None = ", ".join(str(x) for x in drop_hint if x)
            elif isinstance(drop_hint, str) and drop_hint.strip():
                drop_hint_str = drop_hint.strip()
            else:
                drop_hint_str = None

            item: dict[str, Any] = {
                "code": code,
                "stage_id": stage_id,
                "name": stage_name,
                "category": "activity",
                "open_now": open_now,
                "activity": dict(activity_meta),
                "fight_stage_value": value or code,
            }
            if drop_hint_str:
                item["drop_hint"] = drop_hint_str
            results.append(item)

    return results


def _classify_stage_category(code: str, raw_category: Any = None) -> str:
    if isinstance(raw_category, str) and raw_category.strip():
        return raw_category.strip().lower()
    series = extract_resource_series(code)
    if series is not None:
        return "chip" if series.startswith("PR-") else "resource"
    upper = code.strip().upper()
    if upper.startswith("ANNIHILATION") or "@ANNIHILATION" in upper:
        return "annihilation"
    if upper.startswith(("H", "S", "TR-")) or (
        len(upper) >= 3 and upper[0].isdigit() and "-" in upper
    ):
        return "main"
    return "other"


def _load_local_stages(
    paths: Paths | None = None,
    *,
    resource_dirs: Sequence[Path] | None = None,
) -> list[dict[str, Any]]:
    stages_file = find_resource_file(
        ("stages.json",),
        paths=paths,
        resource_dirs=resource_dirs,
    )
    if stages_file is None:
        return []
    try:
        raw = json.loads(stages_file.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return []

    records: list[dict[str, Any]] = []
    if isinstance(raw, dict) and "stages" in raw:
        raw = raw["stages"]

    if isinstance(raw, dict):
        for key, val in raw.items():
            if not isinstance(val, dict):
                continue
            code = str(val.get("code") or key).strip()
            stage_id = str(
                val.get("stageId") or val.get("stage_id") or val.get("id") or key
            ).strip()
            name = str(val.get("name") or code).strip()
            drop_hint = val.get("drop_hint") or val.get("dropHint")
            drop_hint_clean = (
                str(drop_hint) if isinstance(drop_hint, str) and drop_hint.strip() else None
            )
            category = _classify_stage_category(code, val.get("category") or val.get("zone"))
            records.append(
                {
                    "code": code,
                    "stage_id": stage_id,
                    "name": name,
                    "category": category,
                    "drop_hint": drop_hint_clean,
                    "fight_stage_value": str(val.get("fight_stage_value") or code),
                }
            )
    elif isinstance(raw, list):
        for val in raw:
            if not isinstance(val, dict):
                continue
            code = str(val.get("code") or val.get("stageId") or val.get("stage_id") or "").strip()
            if not code:
                continue
            stage_id = str(
                val.get("stageId") or val.get("stage_id") or val.get("id") or code
            ).strip()
            name = str(val.get("name") or code).strip()
            drop_hint = val.get("drop_hint") or val.get("dropHint")
            drop_hint_clean = (
                str(drop_hint) if isinstance(drop_hint, str) and drop_hint.strip() else None
            )
            category = _classify_stage_category(code, val.get("category") or val.get("zone"))
            records.append(
                {
                    "code": code,
                    "stage_id": stage_id,
                    "name": name,
                    "category": category,
                    "drop_hint": drop_hint_clean,
                    "fight_stage_value": str(val.get("fight_stage_value") or code),
                }
            )
    return records


def _load_stage_activity(
    paths: Paths | None = None,
    *,
    activity_file: Path | None = None,
) -> Any:
    target = activity_file or (paths.stage_activity_json if paths is not None else None)
    if target is None or not target.is_file():
        return None
    try:
        return json.loads(target.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None


def _stage_matches_query(item: dict[str, Any], query_norm: str) -> int:
    """Return match priority (higher = better, 0 = no match)."""
    code = str(item.get("code", "")).casefold()
    stage_id = str(item.get("stage_id", "")).casefold()
    fight_val = str(item.get("fight_stage_value", "")).casefold()
    name = str(item.get("name", "")).casefold()
    category = str(item.get("category", "")).casefold()
    drop_hint = str(item.get("drop_hint", "")).casefold()
    act = item.get("activity")
    act_name = str(act.get("name", "")).casefold() if isinstance(act, dict) else ""

    if query_norm in {code, stage_id, fight_val}:
        return 100
    if query_norm == name:
        return 95
    if code.startswith(query_norm) or fight_val.startswith(query_norm):
        return 85
    if query_norm in name or query_norm in code or query_norm in stage_id:
        return 75
    if query_norm in drop_hint or query_norm in act_name or query_norm == category:
        return 60
    return 0


def stage_catalog(
    *,
    query: str | None = None,
    client_type: str = "Official",
    open_today: bool = False,
    include_activity: bool = True,
    limit: int = 50,
    now: datetime | None = None,
    paths: Paths | None = None,
    resource_dirs: Sequence[Path] | None = None,
    activity_file: Path | None = None,
) -> dict[str, Any]:
    """Query the merged Arknights stage catalog with live open status (MCP_SPEC.md §8)."""
    if limit < 1:
        raise MaacpError(
            ErrorCode.SCHEMA_INVALID,
            "limit must be >= 1",
            details={"limit": limit},
        )

    # Validates client_type and computes server local time
    local_now = server_now(client_type, now=now)
    now_utc = local_now.astimezone(UTC)

    raw_activity = _load_stage_activity(paths=paths, activity_file=activity_file)
    activity_section = _select_server_activity_section(raw_activity, client_type)
    resource_all_open = _is_resource_collection_active(activity_section, now_utc)

    # Merge built-in resource/chip stages with local stages.json (local overrides metadata)
    merged_by_code: dict[str, dict[str, Any]] = {}
    for entry in builtin_resource_stages():
        code = entry["code"]
        item: dict[str, Any] = {
            "code": code,
            "stage_id": entry["stage_id"],
            "name": entry["name"],
            "category": entry["category"],
            "open_now": is_resource_stage_open(
                code, client_type, now=now_utc, all_open=resource_all_open
            ),
            "open_days": entry["open_days"],
            "drop_hint": entry["drop_hint"],
            "fight_stage_value": entry["fight_stage_value"],
        }
        merged_by_code[code.casefold()] = item

    for local in _load_local_stages(paths=paths, resource_dirs=resource_dirs):
        code = local["code"]
        key = code.casefold()
        open_days = get_open_days(code)
        open_now = is_resource_stage_open(
            code, client_type, now=now_utc, all_open=resource_all_open
        )
        existing = merged_by_code.get(key)
        item = {
            "code": code,
            "stage_id": local["stage_id"],
            "name": local["name"],
            "category": local["category"],
            "open_now": open_now,
            "fight_stage_value": local["fight_stage_value"],
        }
        if open_days is not None:
            item["open_days"] = open_days
        drop_hint = local.get("drop_hint") or (existing.get("drop_hint") if existing else None)
        if drop_hint:
            item["drop_hint"] = drop_hint
        merged_by_code[key] = item

    all_items: list[dict[str, Any]] = list(merged_by_code.values())

    if include_activity:
        activity_stages = _parse_activity_stages(activity_section, now_utc)
        all_items.extend(activity_stages)

    if open_today:
        all_items = [item for item in all_items if item.get("open_now") is True]

    if query is not None and query.strip():
        q_norm = query.strip().casefold()
        scored: list[tuple[int, dict[str, Any]]] = []
        for item in all_items:
            score = _stage_matches_query(item, q_norm)
            if score > 0:
                scored.append((score, item))
        scored.sort(key=lambda pair: (-pair[0], str(pair[1].get("code", ""))))
        filtered = [pair[1] for pair in scored[:limit]]
    else:
        filtered = all_items[:limit]

    return {
        "ok": True,
        "now_server_time": local_now.isoformat(timespec="seconds"),
        "items": filtered,
    }


__all__ = ["stage_catalog"]
