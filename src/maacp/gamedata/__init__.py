# SPDX-License-Identifier: AGPL-3.0-only
"""Game data services: stage catalog, item lookup, weekday schedule, and battle data."""

from __future__ import annotations

from collections.abc import Sequence
from datetime import datetime
from pathlib import Path
from typing import Any

from maacp.gamedata.battle_data import (
    BattleDataIndex,
    find_resource_file,
    iter_resource_dirs,
    load_battle_data,
)
from maacp.gamedata.items import ItemEntry, ItemIndex, item_lookup
from maacp.gamedata.stages import stage_catalog
from maacp.gamedata.weekday import (
    DAILY_RESET_HOUR,
    RESOURCE_OPEN_DAYS,
    RESOURCE_SERIES_CATALOG,
    SERVER_UTC_OFFSETS,
    extract_resource_series,
    game_day_date,
    game_weekday,
    get_open_days,
    get_server_timezone,
    is_resource_stage_open,
    server_now,
)
from maacp.paths import Paths


class GameDataService:
    """Service container implementation conforming to `GameDataServiceProtocol`."""

    def __init__(
        self,
        paths: Paths | None = None,
        *,
        resource_dirs: Sequence[Path] | None = None,
        activity_file: Path | None = None,
    ) -> None:
        self._paths = paths
        self._resource_dirs = list(resource_dirs) if resource_dirs is not None else None
        self._activity_file = activity_file

    def load_battle_data(self) -> BattleDataIndex:
        """Load the operator/stage index from configured resource paths."""
        return load_battle_data(self._paths, resource_dirs=self._resource_dirs)

    def load_item_index(self) -> ItemIndex:
        """Load the item index from configured resource paths."""
        return ItemIndex.load(self._paths, resource_dirs=self._resource_dirs)

    def stage_catalog(
        self,
        *,
        query: str | None = None,
        client_type: str = "Official",
        open_today: bool = False,
        include_activity: bool = True,
        limit: int = 50,
        now: datetime | None = None,
    ) -> dict[str, Any]:
        """Return merged stage catalog with server-local open status."""
        return stage_catalog(
            query=query,
            client_type=client_type,
            open_today=open_today,
            include_activity=include_activity,
            limit=limit,
            now=now,
            paths=self._paths,
            resource_dirs=self._resource_dirs,
            activity_file=self._activity_file,
        )

    def item_lookup(self, query: str, *, limit: int = 20) -> dict[str, Any]:
        """Look up Arknights items by ID, name, or alias."""
        return item_lookup(
            query,
            limit=limit,
            paths=self._paths,
            resource_dirs=self._resource_dirs,
        )


__all__ = [
    "DAILY_RESET_HOUR",
    "RESOURCE_OPEN_DAYS",
    "RESOURCE_SERIES_CATALOG",
    "SERVER_UTC_OFFSETS",
    "BattleDataIndex",
    "GameDataService",
    "ItemEntry",
    "ItemIndex",
    "extract_resource_series",
    "find_resource_file",
    "game_day_date",
    "game_weekday",
    "get_open_days",
    "get_server_timezone",
    "is_resource_stage_open",
    "item_lookup",
    "iter_resource_dirs",
    "load_battle_data",
    "server_now",
    "stage_catalog",
]
