# SPDX-License-Identifier: AGPL-3.0-only
"""HTTP control plane routes (`/control/health`, `/control/status`, `/control/shutdown`).

Implements ARCHITECTURE.md §2.4–§2.7.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import time
from dataclasses import dataclass, field
from typing import Any

from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import JSONResponse

from maacp._version import __version__
from maacp.core.install.manager import InstallManager
from maacp.daemon.services import Services
from maacp.util.platform import utc_now_iso

logger = logging.getLogger("maacp.daemon.control")

MIN_SHUTDOWN_TIMEOUT_S: float = 1.0
MAX_SHUTDOWN_TIMEOUT_S: float = 300.0


@dataclass
class DaemonRuntimeState:
    """Shared mutable runtime state exposed to `/control/*` endpoints and shutdown hooks."""

    services: Services
    host: str
    port: int
    mcp_url: str
    control_url: str
    launch_args: list[str]
    log_file: str
    pid: int = field(default_factory=os.getpid)
    started_at: str = field(default_factory=utc_now_iso)
    started_mono: float = field(default_factory=time.monotonic)
    version: str = __version__
    ready: bool = False
    shutting_down: bool = False
    shutdown_reason: str | None = None
    shutdown_timeout_s: float = 30.0
    shutdown_event: asyncio.Event | None = None
    loop: asyncio.AbstractEventLoop | None = None

    @property
    def uptime_s(self) -> float:
        return round(max(0.0, time.monotonic() - self.started_mono), 3)

    def bind_loop(self, loop: asyncio.AbstractEventLoop) -> None:
        """Bind the running asyncio loop and create the shutdown coordination event."""
        self.loop = loop
        self.shutdown_event = asyncio.Event()

    def request_shutdown(
        self,
        *,
        timeout_s: float | None = None,
        reason: str = "requested",
    ) -> bool:
        """Idempotently request graceful daemon shutdown from any thread or coroutine.

        Returns `True` if this call initiated shutdown, `False` if already shutting down.
        """
        already = self.shutting_down
        if not already:
            self.shutting_down = True
            self.ready = False
            self.services.shutting_down = True
            self.shutdown_reason = reason
            if timeout_s is not None:
                self.shutdown_timeout_s = max(
                    MIN_SHUTDOWN_TIMEOUT_S,
                    min(MAX_SHUTDOWN_TIMEOUT_S, float(timeout_s)),
                )
            else:
                self.shutdown_timeout_s = float(self.services.settings.daemon.shutdown_timeout_s)
            logger.info(
                "Daemon shutdown requested (reason=%s, timeout_s=%.1f)",
                reason,
                self.shutdown_timeout_s,
            )

        if self.shutdown_event is not None:
            if self.loop is not None and self.loop.is_running():
                try:
                    running = asyncio.get_running_loop()
                except RuntimeError:
                    running = None
                if running is self.loop:
                    self.shutdown_event.set()
                else:
                    self.loop.call_soon_threadsafe(self.shutdown_event.set)
            else:
                self.shutdown_event.set()

        return not already

    def _collect_install_status(self) -> dict[str, Any]:
        installer = self.services.installer
        if installer is not None:
            try:
                return dict(installer.current_status())
            except Exception as exc:
                logger.warning("Failed to query installer.current_status(): %s", exc)
        try:
            return InstallManager(self.services.settings, self.services.paths).current_status()
        except Exception as exc:
            logger.warning("Fallback InstallManager.current_status() failed: %s", exc)
            return {}

    def _collect_instances(self) -> list[dict[str, Any]]:
        manager = self.services.instance_manager
        if manager is None:
            return []
        try:
            return [info.to_status_dict() for info in manager.list_instances()]
        except Exception as exc:
            logger.warning("Failed to list instances for /control/status: %s", exc)
            return []

    def build_health_payload(self) -> dict[str, Any]:
        """Serialize the `/control/health` response payload."""
        return {
            "ok": True,
            "pid": self.pid,
            "ready": self.ready and not self.shutting_down,
            "shutting_down": self.shutting_down,
            "version": self.version,
            "started_at": self.started_at,
            "uptime_s": self.uptime_s,
        }

    def build_status_payload(self) -> dict[str, Any]:
        """Serialize the `/control/status` response payload (ARCHITECTURE.md §2.6)."""
        inst_status = self._collect_install_status()
        instances = self._collect_instances()

        return {
            "ok": True,
            "pid": self.pid,
            "ready": self.ready and not self.shutting_down,
            "shutting_down": self.shutting_down,
            "version": self.version,
            "host": self.host,
            "port": self.port,
            "mcp_url": self.mcp_url,
            "control_url": self.control_url,
            "data_dir": str(self.services.paths.home),
            "log_file": self.log_file,
            "started_at": self.started_at,
            "uptime_s": self.uptime_s,
            "launch_args": list(self.launch_args),
            "core": {
                "installed": bool(inst_status.get("installed", False)),
                "version": inst_status.get("version"),
                "path": inst_status.get("path"),
                "source": inst_status.get("source"),
                "previous_version": inst_status.get("previous_version"),
            },
            "resource": {
                "sha": inst_status.get("resource_sha"),
                "last_updated": inst_status.get("resource_last_updated"),
            },
            "activity": {
                "updated_at": inst_status.get("activity_updated_at"),
                "stale": inst_status.get("activity_stale"),
            },
            "instances": instances,
        }


def mount_control_routes(app: Starlette, state: DaemonRuntimeState) -> None:
    """Register `/control/health`, `/control/status`, and `/control/shutdown` on `app`."""

    async def handle_health(_request: Request) -> JSONResponse:
        return JSONResponse(state.build_health_payload(), status_code=200)

    async def handle_status(_request: Request) -> JSONResponse:
        return JSONResponse(state.build_status_payload(), status_code=200)

    async def handle_shutdown(request: Request) -> JSONResponse:
        timeout_s: float | None = None
        raw_body = await request.body()
        if raw_body.strip():
            try:
                parsed = json.loads(raw_body.decode("utf-8"))
                if isinstance(parsed, dict) and parsed.get("timeout_s") is not None:
                    timeout_s = float(parsed["timeout_s"])
            except (UnicodeDecodeError, json.JSONDecodeError, TypeError, ValueError):
                pass

        initiated = state.request_shutdown(timeout_s=timeout_s, reason="http")
        return JSONResponse(
            {
                "ok": True,
                "accepted": True,
                "initiated": initiated,
                "shutting_down": True,
                "pid": state.pid,
                "timeout_s": state.shutdown_timeout_s,
            },
            status_code=202,
        )

    app.add_route("/control/health", handle_health, methods=["GET"])
    app.add_route("/control/status", handle_status, methods=["GET"])
    app.add_route("/control/shutdown", handle_shutdown, methods=["POST"])


__all__ = [
    "MAX_SHUTDOWN_TIMEOUT_S",
    "MIN_SHUTDOWN_TIMEOUT_S",
    "DaemonRuntimeState",
    "mount_control_routes",
]
