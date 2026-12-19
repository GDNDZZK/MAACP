# SPDX-License-Identifier: AGPL-3.0-only
"""Dependency-injection Services container and cross-workflow service Protocols.

Frozen in W0 so W2–W9 can develop in parallel against typed service interfaces.
"""

from __future__ import annotations

import inspect
from dataclasses import dataclass
from typing import Any, Literal, Protocol, runtime_checkable

from maacp.config import Settings
from maacp.instance.state import InstanceInfo
from maacp.paths import Paths
from maacp.store.db import Database
from maacp.store.refs import RefStore
from maacp.tasks.base import TaskRegistryProtocol


@runtime_checkable
class InstanceManagerProtocol(Protocol):
    """Frozen interface for W2/W3 `InstanceManager`."""

    async def discover(
        self,
        *,
        adb_path: str | None = None,
        extra_ports: list[int] | None = None,
        include_emulator_extras: bool = True,
    ) -> dict[str, Any]: ...

    async def connect(self, **kwargs: Any) -> dict[str, Any]: ...

    async def disconnect(
        self,
        instance_id: str,
        *,
        force: bool = False,
        forget: bool = False,
    ) -> dict[str, Any]: ...

    async def status(self, *, instance_id: str | None = None) -> dict[str, Any]: ...

    def get(self, instance_id: str) -> InstanceInfo: ...

    def list_instances(self) -> list[InstanceInfo]: ...

    async def device_control(
        self,
        instance_id: str,
        commands: str,
        *,
        coord_space: str = "screenshot",
        screenshot_after: bool = False,
        max_side: int | None = None,
        image_format: str = "jpeg",
    ) -> dict[str, Any]: ...

    async def get_latest_screenshot(self, instance_id: str) -> tuple[bytes, str]: ...

    def mark_all_stale(self) -> None: ...

    async def shutdown_all(self, *, timeout_s: float = 30.0) -> None: ...


@runtime_checkable
class RunManagerProtocol(Protocol):
    """Frozen interface for W4a `RunManager`."""

    async def start(
        self,
        instance_id: str,
        task_type: str,
        params: dict[str, Any] | None = None,
        *,
        wait_s: float = 20.0,
        max_events: int = 50,
        progress_cb: Any = None,
    ) -> dict[str, Any]: ...

    async def wait(
        self,
        run_id: str,
        *,
        timeout_s: float = 30.0,
        since_seq: int = 0,
        max_events: int = 50,
        return_on_event: bool = False,
        include_raw: bool = False,
        progress_cb: Any = None,
    ) -> dict[str, Any]: ...

    async def stop(self, run_id: str, *, timeout_s: float = 15.0) -> dict[str, Any]: ...

    async def update_params(self, run_id: str, patch: dict[str, Any]) -> dict[str, Any]: ...

    def get_run(self, run_id: str) -> dict[str, Any]: ...

    def read_events(
        self,
        run_id: str,
        *,
        since: int = 0,
        raw: bool = False,
    ) -> str: ...

    def read_log(self, run_id: str) -> str: ...

    def read_screenshot(self, run_id: str, index: int) -> bytes: ...


@runtime_checkable
class PrtsServiceProtocol(Protocol):
    """Frozen interface for W6 `PrtsService`."""

    async def search(self, **kwargs: Any) -> dict[str, Any]: ...

    async def get(
        self,
        code: str,
        *,
        include_actions: bool = False,
        box_ref: str | None = None,
    ) -> dict[str, Any]: ...

    async def set_search(self, **kwargs: Any) -> dict[str, Any]: ...

    async def set_get(
        self,
        code: str,
        *,
        resolve_members: bool = True,
        materialize: bool = False,
        box_ref: str | None = None,
    ) -> dict[str, Any]: ...

    async def recommendations(self, **kwargs: Any) -> dict[str, Any]: ...

    async def comments(
        self,
        copilot_id: int | str,
        *,
        page: int = 1,
        limit: int = 20,
    ) -> dict[str, Any]: ...

    async def stage_resolve(
        self,
        query: str,
        *,
        difficulty: str | None = None,
        limit: int = 10,
    ) -> dict[str, Any]: ...

    async def user(
        self,
        *,
        user_id: str | None = None,
        user_name: str | None = None,
    ) -> dict[str, Any]: ...

    async def aclose(self) -> None: ...


@runtime_checkable
class InstallerProtocol(Protocol):
    """Frozen interface for W5 `InstallManager`."""

    def current_status(self) -> dict[str, Any]: ...

    async def check_updates(
        self,
        *,
        component: str = "all",
        channel: str | None = None,
        source: str | None = None,
    ) -> dict[str, Any]: ...

    async def start_update(
        self,
        *,
        component: str = "all",
        channel: str | None = None,
        source: str | None = None,
        restart_workers: bool = False,
    ) -> dict[str, Any]: ...

    async def rollback(self) -> dict[str, Any]: ...


@runtime_checkable
class GameDataServiceProtocol(Protocol):
    """Frozen interface for W7 `GameData` (`stage_catalog` / `item_lookup`)."""

    def stage_catalog(
        self,
        *,
        query: str | None = None,
        client_type: str = "Official",
        open_today: bool = False,
        include_activity: bool = True,
        limit: int = 50,
    ) -> dict[str, Any]: ...

    def item_lookup(self, query: str, *, limit: int = 20) -> dict[str, Any]: ...


@runtime_checkable
class BoxServiceProtocol(Protocol):
    """Frozen interface for W7 `BoxStore` & recruit overlay."""

    def query(self, **kwargs: Any) -> dict[str, Any]: ...

    def resolve_ref(self, box_ref: str) -> str: ...

    def overlay_recruit(
        self,
        opers: list[dict[str, Any]],
        *,
        box_ref: str | None = None,
        device_uuid: str | None = None,
    ) -> list[dict[str, Any]]: ...


@runtime_checkable
class CopilotServiceProtocol(Protocol):
    """Frozen interface for W7 copilot validation & v2->v3 migration."""

    async def validate(
        self,
        *,
        copilot_ref: str | None = None,
        json_data: dict[str, Any] | str | None = None,
        path: str | None = None,
        kind: str = "copilot",
    ) -> dict[str, Any]: ...


@runtime_checkable
class InfraServiceProtocol(Protocol):
    """Frozen interface for W7 infrastructure schedule validator."""

    def validate(
        self,
        *,
        json_data: dict[str, Any] | str | None = None,
        path: str | None = None,
        infra_ref: str | None = None,
    ) -> dict[str, Any]: ...


@runtime_checkable
class DepotServiceProtocol(Protocol):
    """Frozen interface for W7 depot exporter."""

    def export(
        self,
        depot_ref: str,
        *,
        fmt: str,
        output: str = "inline",
    ) -> dict[str, Any]: ...


@dataclass(slots=True)
class Services:
    """Central dependency-injection container shared across MCP tools, resources, and daemon.

    Field names match IMPLEMENTATION_PLAN.md §2 (W0).
    """

    settings: Settings
    paths: Paths
    db: Database
    refs: RefStore
    instance_manager: InstanceManagerProtocol | None = None
    run_manager: RunManagerProtocol | None = None
    task_registry: TaskRegistryProtocol | None = None
    prts: PrtsServiceProtocol | None = None
    installer: InstallerProtocol | None = None
    gamedata: GameDataServiceProtocol | None = None
    box: BoxServiceProtocol | None = None
    copilot: CopilotServiceProtocol | None = None
    infra: InfraServiceProtocol | None = None
    depot: DepotServiceProtocol | None = None
    mode: Literal["daemon", "standalone"] = "daemon"
    shutting_down: bool = False

    async def aclose(self) -> None:
        """Gracefully close attached services and flush SQLite."""
        self.shutting_down = True
        if self.prts is not None:
            close_fn = getattr(self.prts, "aclose", None)
            if callable(close_fn):
                res = close_fn()
                if inspect.isawaitable(res):
                    await res
        self.db.close()


__all__ = [
    "BoxServiceProtocol",
    "CopilotServiceProtocol",
    "DepotServiceProtocol",
    "GameDataServiceProtocol",
    "InfraServiceProtocol",
    "InstallerProtocol",
    "InstanceManagerProtocol",
    "PrtsServiceProtocol",
    "RunManagerProtocol",
    "Services",
]
