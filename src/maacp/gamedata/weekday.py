# SPDX-License-Identifier: AGPL-3.0-only
"""Arknights resource/chip stage weekday schedule and 04:00 server daily reset.

Strictly aligned with MCP_SPEC.md §8 (`stage_catalog`).
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta, timezone
from typing import Any

from maacp.errors import ErrorCode, MaacpError

# Server UTC offsets in hours (MCP_SPEC.md §8)
# YoStarEN uses fixed UTC-7 (no DST in Arknights EN).
SERVER_UTC_OFFSETS: dict[str, int] = {
    "Official": 8,
    "Bilibili": 8,
    "txwy": 8,
    "YoStarEN": -7,
    "YoStarJP": 9,
    "YoStarKR": 9,
    # Shorthand aliases
    "CN": 8,
    "TW": 8,
    "US": -7,
    "EN": -7,
    "JP": 9,
    "KR": 9,
}

# Daily reset hour in server local time (04:00)
DAILY_RESET_HOUR = 4

# ISO weekdays: 1=Monday .. 7=Sunday (MCP_SPEC.md §8)
RESOURCE_OPEN_DAYS: dict[str, tuple[int, ...]] = {
    "LS": (1, 2, 3, 4, 5, 6, 7),  # 每天
    "CE": (2, 4, 6, 7),           # 二、四、六、日
    "CA": (2, 3, 5, 7),           # 二、三、五、日
    "AP": (1, 4, 6, 7),           # 一、四、六、日
    "SK": (1, 3, 5, 6),           # 一、三、五、六
    "PR-A": (1, 4, 5, 7),         # 一、四、五、日
    "PR-B": (1, 2, 5, 6),         # 一、二、五、六
    "PR-C": (3, 4, 6, 7),         # 三、四、六、日
    "PR-D": (2, 3, 6, 7),         # 二、三、六、日
}


@dataclass(frozen=True, slots=True)
class ResourceSeriesMeta:
    """Built-in descriptor for a resource or chip farming series."""

    series: str
    title: str
    category: str
    drop_hint: str
    open_days: tuple[int, ...]
    stage_numbers: tuple[int, ...]
    stage_id_prefix: str


RESOURCE_SERIES_CATALOG: dict[str, ResourceSeriesMeta] = {
    "LS": ResourceSeriesMeta(
        series="LS",
        title="战术演习",
        category="resource",
        drop_hint="作战记录",
        open_days=RESOURCE_OPEN_DAYS["LS"],
        stage_numbers=(1, 2, 3, 4, 5, 6),
        stage_id_prefix="wk_kc_",
    ),
    "CE": ResourceSeriesMeta(
        series="CE",
        title="货物运送",
        category="resource",
        drop_hint="龙门币",
        open_days=RESOURCE_OPEN_DAYS["CE"],
        stage_numbers=(1, 2, 3, 4, 5, 6),
        stage_id_prefix="wk_melee_",
    ),
    "CA": ResourceSeriesMeta(
        series="CA",
        title="空中威胁",
        category="resource",
        drop_hint="技巧概要（技能书）",
        open_days=RESOURCE_OPEN_DAYS["CA"],
        stage_numbers=(1, 2, 3, 4, 5),
        stage_id_prefix="wk_fly_",
    ),
    "AP": ResourceSeriesMeta(
        series="AP",
        title="粉碎防御",
        category="resource",
        drop_hint="采购凭证",
        open_days=RESOURCE_OPEN_DAYS["AP"],
        stage_numbers=(1, 2, 3, 4, 5),
        stage_id_prefix="wk_armor_",
    ),
    "SK": ResourceSeriesMeta(
        series="SK",
        title="资源保障",
        category="resource",
        drop_hint="碳素（基建材料）",
        open_days=RESOURCE_OPEN_DAYS["SK"],
        stage_numbers=(1, 2, 3, 4, 5),
        stage_id_prefix="wk_toxic_",
    ),
    "PR-A": ResourceSeriesMeta(
        series="PR-A",
        title="固若金汤",
        category="chip",
        drop_hint="医疗/重装芯片",
        open_days=RESOURCE_OPEN_DAYS["PR-A"],
        stage_numbers=(1, 2),
        stage_id_prefix="pro_a_",
    ),
    "PR-B": ResourceSeriesMeta(
        series="PR-B",
        title="摧枯拉朽",
        category="chip",
        drop_hint="狙击/术师芯片",
        open_days=RESOURCE_OPEN_DAYS["PR-B"],
        stage_numbers=(1, 2),
        stage_id_prefix="pro_b_",
    ),
    "PR-C": ResourceSeriesMeta(
        series="PR-C",
        title="势不可挡",
        category="chip",
        drop_hint="先锋/辅助芯片",
        open_days=RESOURCE_OPEN_DAYS["PR-C"],
        stage_numbers=(1, 2),
        stage_id_prefix="pro_c_",
    ),
    "PR-D": ResourceSeriesMeta(
        series="PR-D",
        title="身先士卒",
        category="chip",
        drop_hint="近卫/特种芯片",
        open_days=RESOURCE_OPEN_DAYS["PR-D"],
        stage_numbers=(1, 2),
        stage_id_prefix="pro_d_",
    ),
}

_SERIES_PATTERNS: tuple[tuple[re.Pattern[str], str], ...] = (
    (re.compile(r"^PR-([ABCD])(?:-\d+)?$", re.IGNORECASE), "PR-"),
    (re.compile(r"^(LS|CE|CA|AP|SK)(?:-\d+)?$", re.IGNORECASE), ""),
)


def get_server_timezone(client_type: str = "Official") -> timezone:
    """Return fixed UTC-offset `timezone` for the given Arknights `client_type`."""
    offset_hours = SERVER_UTC_OFFSETS.get(client_type)
    if offset_hours is None:
        # Case-insensitive fallback
        lowered = client_type.strip().casefold()
        for key, hours in SERVER_UTC_OFFSETS.items():
            if key.casefold() == lowered:
                offset_hours = hours
                break
    if offset_hours is None:
        raise MaacpError(
            ErrorCode.SCHEMA_INVALID,
            f"Unknown client_type: {client_type!r}",
            details={
                "client_type": client_type,
                "supported": ["Official", "Bilibili", "txwy", "YoStarEN", "YoStarJP", "YoStarKR"],
            },
        )
    return timezone(timedelta(hours=offset_hours))


def server_now(
    client_type: str = "Official",
    *,
    now: datetime | None = None,
) -> datetime:
    """Convert `now` (defaults to current UTC time) into the server's local timezone."""
    tz = get_server_timezone(client_type)
    base = datetime.now(tz=UTC) if now is None else (
        now.replace(tzinfo=UTC) if now.tzinfo is None else now
    )
    return base.astimezone(tz)


def game_day_date(
    client_type: str = "Official",
    *,
    now: datetime | None = None,
) -> date:
    """Return the Arknights game date accounting for the 04:00 server daily reset."""
    local_dt = server_now(client_type, now=now)
    shifted = local_dt - timedelta(hours=DAILY_RESET_HOUR)
    return shifted.date()


def game_weekday(
    client_type: str = "Official",
    *,
    now: datetime | None = None,
) -> int:
    """Return the Arknights game ISO weekday (1=Monday .. 7=Sunday) with 04:00 reset."""
    return game_day_date(client_type, now=now).isoweekday()


def extract_resource_series(stage_code: str) -> str | None:
    """Extract canonical resource/chip series (e.g. `CE-6` -> `CE`, `PR-A-2` -> `PR-A`)."""
    clean = stage_code.strip()
    if not clean:
        return None
    for pattern, prefix in _SERIES_PATTERNS:
        m = pattern.match(clean)
        if m:
            return f"{prefix}{m.group(1).upper()}"
    return None


def get_open_days(stage_code: str) -> list[int] | None:
    """Return ISO open weekdays (1=Mon..7=Sun) for a resource/chip stage, or None."""
    series = extract_resource_series(stage_code)
    if series is None:
        return None
    days = RESOURCE_OPEN_DAYS.get(series)
    return list(days) if days is not None else None


def is_resource_stage_open(
    stage_code: str,
    client_type: str = "Official",
    *,
    now: datetime | None = None,
    all_open: bool = False,
) -> bool:
    """Check whether a resource/chip stage is open at `now` for `client_type`.

    Returns True for non-resource stages (e.g. mainline stages) since they are
    permanently open. When `all_open=True` (resourceCollection event active),
    all resource/chip stages are considered open.
    """
    series = extract_resource_series(stage_code)
    if series is None:
        return True
    if all_open:
        return True
    open_days = RESOURCE_OPEN_DAYS.get(series)
    if open_days is None:
        return True
    return game_weekday(client_type, now=now) in open_days


def builtin_resource_stages() -> list[dict[str, Any]]:
    """Generate default built-in resource & chip stage descriptors."""
    items: list[dict[str, Any]] = []
    for meta in RESOURCE_SERIES_CATALOG.values():
        for num in meta.stage_numbers:
            code = f"{meta.series}-{num}"
            items.append(
                {
                    "code": code,
                    "stage_id": f"{meta.stage_id_prefix}{num}",
                    "name": f"{meta.title} {code}",
                    "category": meta.category,
                    "open_days": list(meta.open_days),
                    "drop_hint": meta.drop_hint,
                    "fight_stage_value": code,
                }
            )
    return items


__all__ = [
    "DAILY_RESET_HOUR",
    "RESOURCE_OPEN_DAYS",
    "RESOURCE_SERIES_CATALOG",
    "SERVER_UTC_OFFSETS",
    "ResourceSeriesMeta",
    "builtin_resource_stages",
    "extract_resource_series",
    "game_day_date",
    "game_weekday",
    "get_open_days",
    "get_server_timezone",
    "is_resource_stage_open",
    "server_now",
]
