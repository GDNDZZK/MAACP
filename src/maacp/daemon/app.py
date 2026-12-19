# SPDX-License-Identifier: AGPL-3.0-only
"""Application factory `build_app` wiring all real W1–W8 services into FastMCP.

Frozen signature per IMPLEMENTATION_PLAN.md §2 (W0):
    build_app(settings: Settings, *, mode: Literal["daemon", "standalone"] = "daemon")
        -> tuple[FastMCP, Services]
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
from collections.abc import Callable
from typing import Any, Literal, cast

from fastmcp import FastMCP

from maacp._version import PROJECT_URL, __version__
from maacp.box import BoxService
from maacp.config import Settings
from maacp.copilot.validate import CopilotValidator
from maacp.core.install.manager import InstallManager
from maacp.daemon.services import PrtsServiceProtocol, Services
from maacp.depot.export import DepotExporter
from maacp.errors import ErrorCode, MaacpError
from maacp.gamedata import GameDataService
from maacp.infra.validate import InfraValidator
from maacp.instance.manager import InstanceManager
from maacp.instance.state import DisconnectReason, InstanceInfo, InstanceState
from maacp.mcp.server import register_mcp
from maacp.prts.service import PrtsService
from maacp.runs.manager import RunDriverProtocol, RunManager
from maacp.runs.store import RunStore
from maacp.store.blobs import BlobStore
from maacp.store.db import Database
from maacp.store.refs import RefStore
from maacp.tasks.policy import SERVER_INSTRUCTIONS
from maacp.tasks.registry import build_default_registry
from maacp.worker.protocol import EventFrame

logger = logging.getLogger("maacp.daemon.app")


class InstanceManagerRunDriver(RunDriverProtocol):
    """Bridge adapting W2 `InstanceManager` to W4a `RunManager`'s `RunDriverProtocol`."""

    def __init__(self, instance_manager: InstanceManager) -> None:
        self._instance_manager = instance_manager
        self._subscriptions: dict[
            tuple[str, str], tuple[Callable[[], None], Callable[[], None]]
        ] = {}
        self._bg_tasks: set[asyncio.Task[Any]] = set()

    def get_instance(self, instance_id: str) -> InstanceInfo:
        return self._instance_manager.get(instance_id)

    async def start_task(
        self,
        instance_id: str,
        *,
        run_id: str,
        task_type: str,
        core_type: str,
        core_params: dict[str, Any],
        started_at: str,
        on_event: Callable[[int, dict[str, Any], float], None],
        on_crash: Callable[[int | None, str], None],
    ) -> int:
        handle = await self._instance_manager.begin_run(
            instance_id,
            run_id=run_id,
            task_type=task_type,
            started_at=started_at,
        )

        key = (instance_id, run_id)

        def _event_listener(_inst_id: str, frame: EventFrame) -> None:
            on_event(int(frame.msg), dict(frame.details), float(frame.ts))

        def _lifecycle_listener(
            _inst_id: str,
            reason: DisconnectReason,
            details: dict[str, Any],
        ) -> None:
            if reason is DisconnectReason.CORE_CRASHED:
                raw_exit = details.get("exit_code")
                exit_code = raw_exit if isinstance(raw_exit, int) else None
                msg = str(
                    details.get("message")
                    or details.get("crash_reason")
                    or "Worker process crashed"
                )
                on_crash(exit_code, msg)

        unsub_events = self._instance_manager.subscribe_events(instance_id, _event_listener)
        unsub_lifecycle = self._instance_manager.subscribe_lifecycle(
            instance_id, _lifecycle_listener
        )
        self._subscriptions[key] = (unsub_events, unsub_lifecycle)

        try:
            run_res = await handle.run(core_type, core_params)
        except Exception:
            self._unsubscribe(key)
            await self._instance_manager.end_run(instance_id, run_id=run_id)
            raise

        return run_res.task_id

    async def set_task_params(
        self,
        instance_id: str,
        *,
        task_id: int,
        params: dict[str, Any],
    ) -> bool:
        handle = self._instance_manager.get_worker(instance_id)
        try:
            await handle.set_params(task_id, params)
        except MaacpError as exc:
            if exc.code == ErrorCode.SET_PARAMS_FAILED:
                return False
            raise
        return True

    async def stop_task(self, instance_id: str) -> None:
        handle = self._instance_manager.get_worker(instance_id)
        await handle.stop()

    async def capture_cached_screenshot(self, instance_id: str) -> bytes | None:
        try:
            handle = self._instance_manager.get_worker(instance_id)
            _, png_bytes = await handle.screencap(fresh=False, timeout_s=5.0)
            return png_bytes
        except Exception:
            return None

    def mark_run_finished(
        self,
        instance_id: str,
        run_id: str,
        *,
        state: str,
        latest_refs: dict[str, str] | None = None,
    ) -> None:
        self._unsubscribe((instance_id, run_id))

        if latest_refs:
            for ref_key, ref_val in latest_refs.items():
                if ref_key == "box_ref":
                    with contextlib.suppress(MaacpError):
                        self._instance_manager.update_latest_ref(instance_id, "box_ref", ref_val)
                elif ref_key == "depot_ref":
                    with contextlib.suppress(MaacpError):
                        self._instance_manager.update_latest_ref(instance_id, "depot_ref", ref_val)

        # Synchronously clear active run info so immediate follow-up calls observe `Idle`
        # without deadlocking `disconnect(force=True)` (which holds `record.lock`).
        with contextlib.suppress(MaacpError):
            info = self._instance_manager.get(instance_id)
            if info.run is not None and info.run.run_id == run_id:
                info.run = None
            if state != "crashed" and info.state == InstanceState.RUNNING:
                info.state = InstanceState.IDLE

        if state != "crashed":
            try:
                loop = asyncio.get_running_loop()
            except RuntimeError:
                return
            task = loop.create_task(
                self._finish_end_run(instance_id, run_id),
                name=f"maacp-end-run-{instance_id}-{run_id}",
            )
            self._bg_tasks.add(task)
            task.add_done_callback(self._bg_tasks.discard)

    async def _finish_end_run(self, instance_id: str, run_id: str) -> None:
        try:
            await self._instance_manager.end_run(instance_id, run_id=run_id)
        except Exception:
            logger.debug(
                "Ignoring error finalizing InstanceManager.end_run(%s, %s)",
                instance_id,
                run_id,
                exc_info=True,
            )

    def _unsubscribe(self, key: tuple[str, str]) -> None:
        subs = self._subscriptions.pop(key, None)
        if subs is None:
            return
        unsub_events, unsub_lifecycle = subs
        with contextlib.suppress(Exception):
            unsub_events()
        with contextlib.suppress(Exception):
            unsub_lifecycle()


def build_app(
    settings: Settings,
    *,
    mode: Literal["daemon", "standalone"] = "daemon",
) -> tuple[FastMCP, Services]:
    """Construct and wire the FastMCP application and all real W1–W8 services.

    Args:
        settings: Resolved MAACP configuration.
        mode: `"daemon"` (Streamable HTTP, `stateless_http=True`) or `"standalone"` (in-process).

    Returns:
        `(mcp, services)` tuple ready to be served via Streamable HTTP or stdio.
    """
    paths = settings.paths
    paths.ensure_base_dirs()

    db = Database(paths.db_file)
    blobs = BlobStore(paths.blobs_dir)
    refs = RefStore(
        db,
        blobs,
        copilot_ttl_days=settings.refs.copilot_ttl_days,
        box_keep_per_device=settings.refs.box_keep_per_device,
    )
    refs.expire()

    # W5 Installer & W2/W3 InstanceManager (bidirectional binding)
    installer = InstallManager(settings, paths)
    instance_manager = InstanceManager(settings, paths, installer=installer)
    installer.bind_instance_manager(instance_manager)

    def _resolve_instance_uuid(instance_id: str) -> str | None:
        try:
            return instance_manager.get(instance_id).uuid
        except MaacpError:
            return None

    def _core_version_provider() -> str | None:
        status = installer.current_status()
        ver = status.get("version")
        return str(ver) if isinstance(ver, str) and ver.strip() else None

    # W7 Toolbox services
    gamedata = GameDataService(paths=paths)
    box = BoxService(refs, instance_uuid_resolver=_resolve_instance_uuid)
    depot = DepotExporter(refs, paths=paths, instance_uuid_resolver=_resolve_instance_uuid)
    copilot = CopilotValidator(refs=refs, paths=paths)
    infra = InfraValidator(refs=refs, paths=paths)

    # W6 prts.plus service (injected with W7 CopilotValidator & core version provider)
    prts = PrtsService.from_settings(
        settings,
        db=db,
        refs=refs,
        copilot_validator=copilot,
        core_version_provider=_core_version_provider,
        device_uuid_resolver=_resolve_instance_uuid,
    )

    # W4a + W4b full 20-task registry
    task_registry = build_default_registry(strict=True)

    # Assemble Services container before RunManager so PrepareContext.services sees everything
    services = Services(
        settings=settings,
        paths=paths,
        db=db,
        refs=refs,
        instance_manager=instance_manager,
        run_manager=None,
        task_registry=task_registry,
        prts=cast(PrtsServiceProtocol, prts),
        installer=installer,
        gamedata=gamedata,
        box=box,
        copilot=copilot,
        infra=infra,
        depot=depot,
        mode=mode,
    )

    # W4a RunManager wired to W2 InstanceManager via InstanceManagerRunDriver
    run_store = RunStore(db, paths)
    run_driver = InstanceManagerRunDriver(instance_manager)
    run_manager = RunManager(
        driver=run_driver,
        registry=task_registry,
        store=run_store,
        settings=settings,
        paths=paths,
        refs=refs,
        services=services,
    )
    services.run_manager = run_manager

    # Bidirectional binding: disconnect(force=True) / shutdown_all -> RunManager.stop
    async def _stop_run(run_id: str, timeout_s: float) -> dict[str, Any]:
        return await run_manager.stop(run_id, timeout_s=timeout_s)

    instance_manager.bind_run_stopper(_stop_run)

    # Note: In fastmcp >= 2.14, pass `stateless_http=True` to `mcp.http_app(...)`
    # or `mcp.run(..., stateless_http=True)` rather than the FastMCP constructor.
    mcp = FastMCP(
        name="maacp",
        instructions=SERVER_INSTRUCTIONS,
        version=__version__,
        website_url=PROJECT_URL,
    )
    register_mcp(mcp, services)

    return mcp, services


__all__ = ["InstanceManagerRunDriver", "build_app"]
