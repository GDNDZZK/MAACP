# SPDX-License-Identifier: AGPL-3.0-only
"""Runtime Arknights module table builder & 7-day cache for v2 -> v3 copilot migration.

Downloads `zh_CN/gamedata/excel/uniequip_table.json` on demand from
`Kengxxiao/ArknightsGameData` and caches the compact derived lookup table locally
for 7 days. Never bundles upstream game data in the repository (MCP_SPEC.md §7.3).
"""

from __future__ import annotations

import contextlib
import json
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

import httpx

from maacp._version import __version__
from maacp.gamedata.battle_data import BattleDataIndex
from maacp.paths import Paths
from maacp.util.atomic import atomic_write_json
from maacp.util.platform import format_iso_utc, parse_iso_utc, utc_now

DEFAULT_UNIEQUIP_URL = (
    "https://raw.githubusercontent.com/Kengxxiao/ArknightsGameData/master/"
    "zh_CN/gamedata/excel/uniequip_table.json"
)
MODULE_TABLE_TTL_SECONDS = 7 * 86400  # 7 days
MODULE_TABLE_CACHE_FILENAME = "module_table.json"


@dataclass(slots=True)
class ModuleTable:
    """Mapping from operator char_id / name to ordered list of module type letters.

    Example entry: `["", "X", "Y"]` where index 0 is the original module (`""`),
    index 1 is `X`, index 2 is `Y`.
    """

    by_char_id: dict[str, list[str]] = field(default_factory=dict)
    by_name: dict[str, list[str]] = field(default_factory=dict)
    fetched_at: str | None = None

    def lookup(
        self,
        oper_name_or_id: str,
        *,
        battle_data: BattleDataIndex | None = None,
    ) -> list[str] | None:
        """Look up ordered module letter list for an operator name or `char_id`."""
        clean = oper_name_or_id.strip()
        if not clean:
            return None
        if clean in self.by_char_id:
            return self.by_char_id[clean]
        if clean in self.by_name:
            return self.by_name[clean]
        norm = clean.casefold()
        for name, mods in self.by_name.items():
            if name.casefold() == norm:
                return mods
        if battle_data is not None:
            char_id = battle_data.get_char_id(clean)
            if char_id and char_id in self.by_char_id:
                return self.by_char_id[char_id]
        return None

    def to_cache_dict(self) -> dict[str, Any]:
        return {
            "fetched_at": self.fetched_at or format_iso_utc(utc_now()),
            "by_char_id": self.by_char_id,
            "by_name": self.by_name,
        }

    @classmethod
    def from_cache_dict(cls, payload: dict[str, Any]) -> ModuleTable:
        raw_by_id = payload.get("by_char_id")
        raw_by_name = payload.get("by_name")
        by_char_id = (
            {str(k): [str(x) for x in v] for k, v in raw_by_id.items() if isinstance(v, list)}
            if isinstance(raw_by_id, dict)
            else {}
        )
        by_name = (
            {str(k): [str(x) for x in v] for k, v in raw_by_name.items() if isinstance(v, list)}
            if isinstance(raw_by_name, dict)
            else {}
        )
        fetched_at = payload.get("fetched_at")
        return cls(
            by_char_id=by_char_id,
            by_name=by_name,
            fetched_at=str(fetched_at) if isinstance(fetched_at, str) else None,
        )


def build_module_table_from_uniequip(
    raw_table: dict[str, Any],
    *,
    battle_data: BattleDataIndex | None = None,
    fetched_at: str | None = None,
) -> ModuleTable:
    """Build a `ModuleTable` from ArknightsGameData `uniequip_table.json` payload.

    Uses `charEquip` for module index order and `equipDict[*].typeName2` for the
    module type letter (`""` for original module where `typeName2` is null/empty).
    """
    char_equip = raw_table.get("charEquip")
    equip_dict = raw_table.get("equipDict")
    if not isinstance(char_equip, dict) or not isinstance(equip_dict, dict):
        return ModuleTable(fetched_at=fetched_at or format_iso_utc(utc_now()))

    by_char_id: dict[str, list[str]] = {}
    by_name: dict[str, list[str]] = {}

    for char_id_raw, equip_ids in char_equip.items():
        if not isinstance(equip_ids, list):
            continue
        char_id = str(char_id_raw).strip()
        if not char_id:
            continue
        letters: list[str] = []
        for eq_id in equip_ids:
            eq_obj = equip_dict.get(str(eq_id))
            if not isinstance(eq_obj, dict):
                letters.append("")
                continue
            type_name_2 = eq_obj.get("typeName2")
            if type_name_2 is None or not str(type_name_2).strip():
                letters.append("")
            else:
                letters.append(str(type_name_2).strip().upper())

        by_char_id[char_id] = letters
        if battle_data is not None:
            op_name = battle_data.get_operator_name(char_id)
            if op_name:
                by_name[op_name] = letters

    return ModuleTable(
        by_char_id=by_char_id,
        by_name=by_name,
        fetched_at=fetched_at or format_iso_utc(utc_now()),
    )


class ModuleTableStore:
    """On-demand downloader and 7-day local cache for `ModuleTable`."""

    def __init__(
        self,
        paths: Paths | None = None,
        *,
        cache_file: Path | None = None,
        url: str = DEFAULT_UNIEQUIP_URL,
        ttl_seconds: int = MODULE_TABLE_TTL_SECONDS,
        timeout_s: float = 15.0,
        http_client: httpx.AsyncClient | None = None,
    ) -> None:
        self._paths = paths
        self._cache_file = (
            cache_file
            if cache_file is not None
            else (paths.cache_dir / MODULE_TABLE_CACHE_FILENAME if paths is not None else None)
        )
        self._url = url
        self._ttl_seconds = ttl_seconds
        self._timeout_s = timeout_s
        self._http_client = http_client

    @property
    def cache_file(self) -> Path | None:
        return self._cache_file

    def load_cached(self, *, now: datetime | None = None) -> ModuleTable | None:
        """Load local cached `ModuleTable` if present and within TTL."""
        if self._cache_file is None or not self._cache_file.is_file():
            return None
        try:
            payload = json.loads(self._cache_file.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return None
        if not isinstance(payload, dict):
            return None

        fetched_raw = payload.get("fetched_at")
        if not isinstance(fetched_raw, str):
            return None
        try:
            fetched_dt = parse_iso_utc(fetched_raw)
        except ValueError:
            return None

        current = now or utc_now()
        if current - fetched_dt > timedelta(seconds=self._ttl_seconds):
            return None
        return ModuleTable.from_cache_dict(payload)

    def save_cache(self, table: ModuleTable) -> None:
        """Atomically persist `ModuleTable` to local cache."""
        if self._cache_file is None:
            return
        with contextlib.suppress(OSError):
            atomic_write_json(self._cache_file, table.to_cache_dict(), indent=None)

    async def get_or_fetch(
        self,
        *,
        battle_data: BattleDataIndex | None = None,
        allow_network: bool = True,
        now: datetime | None = None,
    ) -> ModuleTable | None:
        """Return a fresh `ModuleTable` from local cache or fetch it from GitHub.

        Gracefully returns `None` if offline or if the upstream fetch fails.
        """
        cached = self.load_cached(now=now)
        if cached is not None:
            # Backfill name index if battle_data was loaded after cache creation
            if battle_data is not None and cached.by_char_id:
                for char_id, mods in cached.by_char_id.items():
                    name = battle_data.get_operator_name(char_id)
                    if name and name not in cached.by_name:
                        cached.by_name[name] = mods
            return cached

        if not allow_network:
            return None

        try:
            headers = {
                "User-Agent": f"MAACP/{__version__} (+https://github.com/GDNDZZK/MAACP)",
                "Accept": "application/json",
            }
            if self._http_client is not None:
                resp = await self._http_client.get(
                    self._url, headers=headers, timeout=self._timeout_s
                )
            else:
                async with httpx.AsyncClient(
                    timeout=self._timeout_s, follow_redirects=True
                ) as client:
                    resp = await client.get(self._url, headers=headers)
            resp.raise_for_status()
            raw_json = resp.json()
        except (httpx.HTTPError, ValueError, OSError):
            return None

        if not isinstance(raw_json, dict):
            return None

        fetched_at = format_iso_utc(now or utc_now())
        table = build_module_table_from_uniequip(
            raw_json, battle_data=battle_data, fetched_at=fetched_at
        )
        self.save_cache(table)
        return table


__all__ = [
    "DEFAULT_UNIEQUIP_URL",
    "MODULE_TABLE_CACHE_FILENAME",
    "MODULE_TABLE_TTL_SECONDS",
    "ModuleTable",
    "ModuleTableStore",
    "build_module_table_from_uniequip",
]
