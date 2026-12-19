# SPDX-License-Identifier: AGPL-3.0-only
"""InstanceManager: instance registry, three-state machine, locking, and device_control wiring.

Strictly aligned with ARCHITECTURE.md §2.7, §3, §4.1, §4.5, §5.4, §7.4 and
MCP_SPEC.md §2.1–§2.5. Satisfies `maacp.daemon.services.InstanceManagerProtocol`.
"""

from __future__ import annotations

import asyncio
import contextlib
import inspect
import json
import logging
import os
import time
from collections import deque
from collections.abc import AsyncIterator, Awaitable, Callable, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal

from maacp.config import Settings
from maacp.core.enums import AsstMsg
from maacp.errors import ErrorCode, MaacpError, WarningCode, WarningDict, make_warning
from maacp.instance.adb import AdbHelper
from maacp.instance.control_dsl import (
    CallbackDeviceDriver,
    DslExecutionResult,
    execute_dsl,
    parse_dsl,
)
from maacp.instance.coords import CoordMapper, validate_coord_space
from maacp.instance.discover import discover_devices, is_core_installed
from maacp.instance.imaging import (
    encode_screenshot,
    validate_image_format,
    validate_max_side,
)
from maacp.instance.state import (
    ActiveRunInfo,
    DisconnectReason,
    FrameInfo,
    InstanceInfo,
    InstanceState,
    WorkerInfo,
    derive_instance_id,
    validate_instance_id,
)
from maacp.paths import Paths
from maacp.util.platform import PlatformInfo, get_platform_info, utc_now_iso
from maacp.worker.main import ENV_CORE_BACKEND
from maacp.worker.protocol import (
    ConnectArgs,
    ConnectExtras,
    EventFrame,
    InitArgs,
    ResponseFrame,
    Size2D,
    WorkerOp,
)
from maacp.worker.supervisor import (
    DEFAULT_HEARTBEAT_INTERVAL_S,
    DEFAULT_HEARTBEAT_MAX_FAILURES,
    DEFAULT_HEARTBEAT_TIMEOUT_S,
    WorkerCrashInfo,
    WorkerHandle,
    WorkerSupervisor,
)

if TYPE_CHECKING:
    from maacp.daemon.services import InstallerProtocol

logger = logging.getLogger("maacp.instance.manager")

AUTO_RECONNECT_WINDOW_S: float = 600.0  # 10 minutes (ARCHITECTURE.md §3)
AUTO_RECONNECT_MAX_ATTEMPTS: int = 3
AUTO_RECONNECT_BACKOFF_S: float = 0.2
MAX_CONNECT_TIMEOUT_S: float = 55.0

VALID_TOUCH_MODES: frozenset[str] = frozenset(
    {"minitouch", "maatouch", "adb", "MacPlayTools", "MaaFwAdb", "MumuExtras"}
)
VALID_CLIENT_TYPES: frozenset[str] = frozenset(
    {"Official", "Bilibili", "txwy", "YoStarEN", "YoStarJP", "YoStarKR"}
)

InstanceEventCallback = Callable[[str, EventFrame], Any]
InstanceLifecycleCallback = Callable[[str, DisconnectReason, dict[str, Any]], Any]
RunStopCallback = Callable[[str, float], Awaitable[Any]]
DiscoverDevicesFn = Callable[..., Awaitable[dict[str, Any]]]


@dataclass(frozen=True, slots=True)
class ConnectParams:
    """Saved connection parameters used for `auto_reconnect` and stale worker restarts."""

    address: str
    instance_id: str
    adb_path: str | None
    config: str
    touch_mode: str
    client_type: str
    extras: ConnectExtras | None
    deployment_with_pause: bool
    adb_lite: bool
    kill_adb_on_exit: bool
    auto_reconnect: bool
    timeout_s: float
    backend: str | None = None
    extra_env: Mapping[str, str] | None = None


@dataclass(slots=True)
class _InstanceRecord:
    """Internal mutable state for a single managed instance."""

    info: InstanceInfo
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    coords: CoordMapper = field(default_factory=CoordMapper)
    handle: WorkerHandle | None = None
    connecting: bool = False
    generation: int = 0
    last_connect_params: ConnectParams | None = None
    run_started_mono: float | None = None
    latest_screenshot: tuple[bytes, str] | None = None
    reconnect_timestamps: deque[float] = field(default_factory=deque)
    reconnect_task: asyncio.Task[None] | None = None

    def snapshot_info(self) -> InstanceInfo:
        """Refresh dynamic `elapsed_s` if a run is active and return `InstanceInfo`."""
        if self.info.run is not None and self.run_started_mono is not None:
            elapsed = max(0.0, time.monotonic() - self.run_started_mono)
            self.info.run = ActiveRunInfo(
                run_id=self.info.run.run_id,
                type=self.info.run.type,
                started_at=self.info.run.started_at,
                elapsed_s=elapsed,
            )
        return self.info


class EventStream:
    """Async iterator / context manager for streaming `EventFrame`s of an instance."""

    def __init__(
        self,
        unsubscribe_fn: Callable[[], None],
        queue: asyncio.Queue[EventFrame | None],
    ) -> None:
        self._unsubscribe_fn = unsubscribe_fn
        self._queue = queue
        self._closed = False

    @property
    def queue(self) -> asyncio.Queue[EventFrame | None]:
        return self._queue

    def close(self) -> None:
        if not self._closed:
            self._closed = True
            self._unsubscribe_fn()
            with contextlib.suppress(Exception):
                self._queue.put_nowait(None)

    async def get(self, *, timeout_s: float | None = None) -> EventFrame | None:
        if timeout_s is None:
            return await self._queue.get()
        return await asyncio.wait_for(self._queue.get(), timeout=timeout_s)

    async def __aenter__(self) -> EventStream:
        return self

    async def __aexit__(self, *_exc: object) -> None:
        self.close()

    def __aiter__(self) -> AsyncIterator[EventFrame]:
        return self._iterate()

    async def _iterate(self) -> AsyncIterator[EventFrame]:
        try:
            while True:
                item = await self._queue.get()
                if item is None:
                    return
                yield item
        finally:
            self.close()


def _parse_ocr_static_options(ocr_spec: str) -> dict[str, str]:
    """Convert `settings.core.ocr` (`cpu`, `gpu:<n>`, etc.) into `AsstSetStaticOption` map."""
    spec = ocr_spec.strip().lower()
    if not spec or spec == "cpu":
        return {"CpuOCR": "1"}
    if ":" in spec:
        kind, raw_idx = spec.split(":", 1)
        idx = raw_idx.strip() or "0"
        if kind in {"gpu", "webgpu", "directml"}:
            return {"GpuOCR": idx}
    if spec == "gpu":
        return {"GpuOCR": "0"}
    return {"CpuOCR": "1"}


def _parse_connect_extras(raw: Any) -> ConnectExtras | None:
    """Validate and convert `extras` argument into `ConnectExtras`."""
    if raw is None:
        return None
    if isinstance(raw, ConnectExtras):
        return raw
    if not isinstance(raw, Mapping):
        raise MaacpError(
            ErrorCode.SCHEMA_INVALID,
            "extras must be an object with keys 'name' and 'json'",
            details={"extras": raw},
        )
    name = raw.get("name")
    payload = raw.get("json")
    if not isinstance(name, str) or not name.strip() or not isinstance(payload, Mapping):
        raise MaacpError(
            ErrorCode.SCHEMA_INVALID,
            "extras requires non-empty string 'name' and object 'json'",
            details={"extras": dict(raw)},
        )
    return ConnectExtras(name=name.strip(), json=dict(payload))


def _extract_size_from_details(details: Mapping[str, Any]) -> Size2D | None:
    inner = details.get("details")
    sources = (inner, details) if isinstance(inner, Mapping) else (details,)
    for src in sources:
        w = src.get("width", src.get("w"))
        h = src.get("height", src.get("h"))
        if isinstance(w, (int, float)) and isinstance(h, (int, float)) and w > 0 and h > 0:
            return Size2D(w=int(w), h=int(h))
    return None


def _read_json_file(path: Path) -> dict[str, Any] | None:
    if not path.is_file():
        return None
    try:
        parsed = json.loads(path.read_text(encoding="utf-8"))
        return parsed if isinstance(parsed, dict) else None
    except (OSError, json.JSONDecodeError):
        return None


def _is_fake_backend(backend: str | None) -> bool:
    if not backend:
        return False
    spec = backend.strip()
    return spec == "fake" or spec.startswith("fake:")


class InstanceManager:
    """Manages MAA instances, state transitions, worker lifecycle, and `device_control`."""

    def __init__(
        self,
        settings: Settings,
        paths: Paths | None = None,
        *,
        supervisor: WorkerSupervisor | None = None,
        adb_helper: AdbHelper | None = None,
        installer: InstallerProtocol | None = None,
        discover_fn: DiscoverDevicesFn | None = None,
        platform_info: PlatformInfo | None = None,
        backend: str | None = None,
        extra_worker_env: Mapping[str, str] | None = None,
        heartbeat_interval_s: float = DEFAULT_HEARTBEAT_INTERVAL_S,
        heartbeat_timeout_s: float = DEFAULT_HEARTBEAT_TIMEOUT_S,
        heartbeat_max_failures: int = DEFAULT_HEARTBEAT_MAX_FAILURES,
        enable_heartbeat: bool = True,
        auto_reconnect_window_s: float = AUTO_RECONNECT_WINDOW_S,
        auto_reconnect_max_attempts: int = AUTO_RECONNECT_MAX_ATTEMPTS,
        auto_reconnect_backoff_s: float = AUTO_RECONNECT_BACKOFF_S,
        clock_fn: Callable[[], float] = time.monotonic,
    ) -> None:
        self._settings = settings
        self._paths = paths or settings.paths
        self._platform = platform_info or get_platform_info()
        self._installer = installer
        self._discover_fn: DiscoverDevicesFn = discover_fn or discover_devices
        self._clock_fn = clock_fn

        # Allow enabling FakeBackend via explicit argument or MAACP_CORE_BACKEND env var.
        env_backend = os.environ.get(ENV_CORE_BACKEND, "").strip() or None
        self._default_backend: str | None = backend if backend is not None else env_backend
        self._extra_worker_env: dict[str, str] | None = (
            dict(extra_worker_env) if extra_worker_env else None
        )

        self._supervisor = supervisor or WorkerSupervisor(
            self._paths,
            log_level=settings.daemon.log_level,
            default_backend=self._default_backend,
            heartbeat_interval_s=heartbeat_interval_s,
            heartbeat_timeout_s=heartbeat_timeout_s,
            heartbeat_max_failures=heartbeat_max_failures,
            enable_heartbeat=enable_heartbeat,
        )
        self._adb_helper = adb_helper or AdbHelper(
            settings=settings,
            paths=self._paths,
            platform_info=self._platform,
        )

        self._auto_reconnect_window_s = max(0.0, float(auto_reconnect_window_s))
        self._auto_reconnect_max_attempts = max(0, int(auto_reconnect_max_attempts))
        self._auto_reconnect_backoff_s = max(0.0, float(auto_reconnect_backoff_s))

        self._instances: dict[str, _InstanceRecord] = {}
        self._event_listeners: list[tuple[str | None, InstanceEventCallback]] = []
        self._lifecycle_listeners: list[tuple[str | None, InstanceLifecycleCallback]] = []
        self._run_stopper: RunStopCallback | None = None
        self._bg_tasks: set[asyncio.Task[Any]] = set()
        self._shutting_down = False

    # -- Properties & bindings ----------------------------------------------

    @property
    def supervisor(self) -> WorkerSupervisor:
        return self._supervisor

    @property
    def adb_helper(self) -> AdbHelper:
        return self._adb_helper

    @property
    def paths(self) -> Paths:
        return self._paths

    @property
    def settings(self) -> Settings:
        return self._settings

    def bind_installer(self, installer: InstallerProtocol) -> None:
        self._installer = installer

    def bind_run_stopper(self, callback: RunStopCallback) -> None:
        """Register an optional `RunManager.stop(run_id, timeout_s)` callback."""
        self._run_stopper = callback

    # -- Queries & inspection -----------------------------------------------

    def _require_record(self, instance_id: str) -> _InstanceRecord:
        record = self._instances.get(instance_id)
        if record is None:
            raise MaacpError(
                ErrorCode.INSTANCE_NOT_FOUND,
                f"Instance {instance_id!r} not found",
                details={"instance_id": instance_id},
                hint="调用 instance_status 查看已注册实例，或先调用 instance_connect 连接设备",
            )
        return record

    def get(self, instance_id: str) -> InstanceInfo:
        """Return `InstanceInfo` for `instance_id` or raise `INSTANCE_NOT_FOUND`."""
        return self._require_record(instance_id).snapshot_info()

    def list_instances(self) -> list[InstanceInfo]:
        """Return snapshots for all registered instances."""
        return [rec.snapshot_info() for rec in self._instances.values()]

    def has_running(self) -> bool:
        """Return True if any registered instance is currently `Running`."""
        return any(rec.info.state == InstanceState.RUNNING for rec in self._instances.values())

    def running_instance_ids(self) -> list[str]:
        """Return IDs of all instances currently in `Running` state."""
        return [
            rec.info.instance_id
            for rec in self._instances.values()
            if rec.info.state == InstanceState.RUNNING
        ]

    def get_worker(self, instance_id: str) -> WorkerHandle:
        """Return the active `WorkerHandle` for `instance_id` or raise `NOT_CONNECTED`."""
        record = self._require_record(instance_id)
        if record.handle is None or record.info.state == InstanceState.DISCONNECTED:
            raise MaacpError(
                ErrorCode.NOT_CONNECTED,
                f"Instance {instance_id!r} is not connected",
                details={"instance_id": instance_id, "state": record.info.state.value},
                hint="先调用 instance_connect 连接设备",
            )
        return record.handle

    def get_coords(self, instance_id: str) -> CoordMapper:
        """Return the `CoordMapper` for `instance_id`."""
        return self._require_record(instance_id).coords

    def update_latest_ref(
        self,
        instance_id: str,
        kind: Literal["box_ref", "depot_ref"],
        ref_id: str | None,
    ) -> None:
        """Update `latest_refs[kind]` on `instance_id` (used by RunManager after OperBox/Depot)."""
        record = self._require_record(instance_id)
        record.info.latest_refs[kind] = ref_id

    # -- Subscription API (for RunManager & integration tests) --------------

    def subscribe_events(
        self,
        instance_id: str | None,
        callback: InstanceEventCallback,
    ) -> Callable[[], None]:
        """Subscribe to raw `EventFrame`s for `instance_id` (or all instances if `None`)."""
        entry = (instance_id, callback)
        self._event_listeners.append(entry)

        def _unsubscribe() -> None:
            with contextlib.suppress(ValueError):
                self._event_listeners.remove(entry)

        return _unsubscribe

    def subscribe_lifecycle(
        self,
        instance_id: str | None,
        callback: InstanceLifecycleCallback,
    ) -> Callable[[], None]:
        """Subscribe to disconnect / crash transitions for `instance_id` (or all if `None`)."""
        entry = (instance_id, callback)
        self._lifecycle_listeners.append(entry)

        def _unsubscribe() -> None:
            with contextlib.suppress(ValueError):
                self._lifecycle_listeners.remove(entry)

        return _unsubscribe

    def event_stream(self, instance_id: str | None = None) -> EventStream:
        """Return an async-iterable `EventStream` receiving `EventFrame`s for `instance_id`."""
        queue: asyncio.Queue[EventFrame | None] = asyncio.Queue()

        def _push(_inst_id: str, frame: EventFrame) -> None:
            queue.put_nowait(frame)

        unsub = self.subscribe_events(instance_id, _push)
        return EventStream(unsub, queue)

    # -- Core / resource path resolution ------------------------------------

    def _resolve_core_root(self) -> Path | None:
        if self._paths.explicit_core_dir is not None and self._paths.explicit_core_dir.is_dir():
            return self._paths.explicit_core_dir
        manifest = _read_json_file(self._paths.core_current_json)
        if manifest:
            rel = manifest.get("path")
            if isinstance(rel, str) and rel.strip():
                candidate = (self._paths.core_dir / rel).resolve()
                if candidate.is_dir():
                    return candidate
            tag = manifest.get("tag")
            if isinstance(tag, str) and tag.strip():
                candidate = self._paths.core_version_dir(tag)
                if candidate.is_dir():
                    return candidate
        return None

    def _resolve_core_lib_dir(self) -> Path | None:
        if self._installer is not None:
            resolver = getattr(self._installer, "resolve_core_lib_dir", None)
            if callable(resolver):
                res = resolver()
                if isinstance(res, Path):
                    return res
        core_root = self._resolve_core_root()
        if core_root is None:
            return None
        lib_sub = core_root / "lib"
        if lib_sub.is_dir():
            return lib_sub
        if (core_root / self._platform.maacore_lib_name).is_file():
            return core_root
        return None

    def _resolve_resource_dirs(self, *, client_type: str) -> list[str]:
        """Build ordered `AsstLoadResource` directories per ARCHITECTURE.md §7.4."""
        if self._installer is not None:
            resolver = getattr(self._installer, "resolve_resource_dirs", None)
            if callable(resolver):
                res = resolver(client_type=client_type)
                if isinstance(res, list):
                    return [str(p) for p in res]

        dirs: list[Path] = []
        core_root = self._resolve_core_root()
        if core_root is not None and (core_root / "resource").is_dir():
            dirs.append(core_root)

        if (
            self._paths.explicit_resource_dir is not None
            and self._paths.explicit_resource_dir.is_dir()
        ):
            dirs.append(self._paths.explicit_resource_dir)
        else:
            res_manifest = _read_json_file(self._paths.resource_overlay_current_json)
            if res_manifest and isinstance(res_manifest.get("sha"), str):
                overlay_root = self._paths.resource_overlay_sha_dir(res_manifest["sha"])
                if overlay_root.is_dir():
                    dirs.append(overlay_root)
                    cache_dir = overlay_root / "cache"
                    if cache_dir.is_dir():
                        dirs.append(cache_dir)

        if self._paths.activity_tasks_json.is_file():
            dirs.append(self._paths.activity_overlay_dir)

        if client_type not in ("Official", "Bilibili") and dirs:
            for base in reversed(dirs):
                global_dir = base / "resource" / "global" / client_type
                if global_dir.is_dir():
                    dirs.append(global_dir)
                    break

        return [str(p) for p in dirs]

    def _read_resource_version(self) -> dict[str, Any] | None:
        manifest = _read_json_file(self._paths.resource_overlay_current_json)
        if not manifest:
            return None
        return {
            "sha": manifest.get("sha"),
            "last_updated": manifest.get("last_updated"),
        }

    def _get_core_status_summary(self) -> dict[str, Any]:
        if self._installer is not None:
            st = self._installer.current_status()
            return {
                "installed": bool(st.get("installed", False)),
                "version": st.get("version"),
                "resource_sha": st.get("resource_sha"),
                "activity_updated_at": st.get("activity_updated_at"),
                "update_in_progress": st.get("update_in_progress"),
            }

        core_manifest = _read_json_file(self._paths.core_current_json)
        res_manifest = _read_json_file(self._paths.resource_overlay_current_json)
        installed = is_core_installed(self._paths)
        version: str | None = None
        if core_manifest and core_manifest.get("tag"):
            version = str(core_manifest["tag"])
        elif installed and self._paths.explicit_core_dir is not None:
            version = "explicit"

        activity_updated_at: str | None = None
        if self._paths.stage_activity_json.is_file():
            with contextlib.suppress(OSError):
                mtime = self._paths.stage_activity_json.stat().st_mtime
                from datetime import UTC, datetime

                activity_updated_at = (
                    datetime.fromtimestamp(mtime, tz=UTC)
                    .isoformat(timespec="seconds")
                    .replace("+00:00", "Z")
                )

        return {
            "installed": installed,
            "version": version,
            "resource_sha": (
                str(res_manifest["sha"])
                if res_manifest and res_manifest.get("sha")
                else None
            ),
            "activity_updated_at": activity_updated_at,
            "update_in_progress": None,
        }

    # -- Public InstanceManagerProtocol methods -----------------------------

    async def discover(
        self,
        *,
        adb_path: str | None = None,
        extra_ports: list[int] | None = None,
        include_emulator_extras: bool = True,
    ) -> dict[str, Any]:
        """Discover devices via W3 `discover_devices` and merge registered instance info."""
        result = await self._discover_fn(
            settings=self._settings,
            paths=self._paths,
            adb_path=adb_path,
            extra_ports=extra_ports,
            include_emulator_extras=include_emulator_extras,
            adb_helper=self._adb_helper,
            platform_info=self._platform,
        )

        # Index registered instances by address for merging.
        by_address: dict[str, list[InstanceInfo]] = {}
        for rec in self._instances.values():
            snap = rec.snapshot_info()
            by_address.setdefault(snap.address, []).append(snap)

        devices = result.get("devices")
        if isinstance(devices, list):
            enriched_devices: list[dict[str, Any]] = []
            for dev in devices:
                if not isinstance(dev, dict):
                    continue
                entry = dict(dev)
                addr = str(entry.get("address", ""))
                matched = by_address.get(addr)
                if matched:
                    primary = next(
                        (m for m in matched if m.state != InstanceState.DISCONNECTED),
                        matched[0],
                    )
                    entry["instance_id"] = primary.instance_id
                    entry["instance_state"] = primary.state.value
                enriched_devices.append(entry)
            result = {**result, "devices": enriched_devices}

        result["registered_instances"] = [
            rec.snapshot_info().to_status_dict() for rec in self._instances.values()
        ]
        return result

    async def connect(
        self,
        address: str = "",
        *,
        instance_id: str | None = None,
        adb_path: str | None = None,
        config: str | None = None,
        touch_mode: str | None = None,
        client_type: str | None = None,
        extras: dict[str, Any] | ConnectExtras | None = None,
        deployment_with_pause: bool | None = None,
        adb_lite: bool | None = None,
        kill_adb_on_exit: bool | None = None,
        auto_reconnect: bool | None = None,
        timeout_s: float = 50.0,
        backend: str | None = None,
        extra_env: Mapping[str, str] | None = None,
        **extra_kwargs: Any,
    ) -> dict[str, Any]:
        """Connect an instance (idempotent for same id+address; spawns and initializes worker)."""
        if extra_kwargs:
            raise MaacpError(
                ErrorCode.SCHEMA_INVALID,
                f"Unexpected arguments to instance_connect: {sorted(extra_kwargs)}",
                details={"unexpected_args": sorted(extra_kwargs)},
            )

        clean_address = address.strip()
        if not clean_address:
            raise MaacpError(
                ErrorCode.SCHEMA_INVALID,
                "address must not be empty",
                details={"field": "address"},
            )

        if (
            isinstance(timeout_s, bool)
            or not isinstance(timeout_s, (int, float))
            or timeout_s <= 0
            or timeout_s > MAX_CONNECT_TIMEOUT_S
        ):
            raise MaacpError(
                ErrorCode.SCHEMA_INVALID,
                f"timeout_s must be in (0, {MAX_CONNECT_TIMEOUT_S}], got {timeout_s!r}",
                details={"timeout_s": timeout_s, "max": MAX_CONNECT_TIMEOUT_S},
            )

        resolved_id = (
            validate_instance_id(instance_id)
            if instance_id is not None
            else derive_instance_id(clean_address)
        )

        eff_config = (config or self._settings.instance_defaults.config).strip() or "General"
        eff_touch_mode = touch_mode or self._settings.instance_defaults.touch_mode
        if eff_touch_mode not in VALID_TOUCH_MODES:
            raise MaacpError(
                ErrorCode.SCHEMA_INVALID,
                f"Invalid touch_mode: {eff_touch_mode!r}",
                details={"touch_mode": eff_touch_mode, "allowed": sorted(VALID_TOUCH_MODES)},
            )
        eff_client_type = client_type or self._settings.instance_defaults.client_type
        if eff_client_type not in VALID_CLIENT_TYPES:
            raise MaacpError(
                ErrorCode.SCHEMA_INVALID,
                f"Invalid client_type: {eff_client_type!r}",
                details={"client_type": eff_client_type, "allowed": sorted(VALID_CLIENT_TYPES)},
            )

        parsed_extras = _parse_connect_extras(extras)
        eff_deploy_pause = (
            self._settings.instance_defaults.deployment_with_pause
            if deployment_with_pause is None
            else bool(deployment_with_pause)
        )
        eff_adb_lite = (
            self._settings.instance_defaults.adb_lite
            if adb_lite is None
            else bool(adb_lite)
        )
        eff_kill_adb = (
            self._settings.adb.kill_adb_on_exit
            if kill_adb_on_exit is None
            else bool(kill_adb_on_exit)
        )
        eff_auto_reconnect = (
            self._settings.instance_defaults.auto_reconnect
            if auto_reconnect is None
            else bool(auto_reconnect)
        )

        record = self._instances.get(resolved_id)
        if record is None:
            record = _InstanceRecord(
                info=InstanceInfo(
                    instance_id=resolved_id,
                    address=clean_address,
                    state=InstanceState.DISCONNECTED,
                    config=eff_config,
                    touch_mode=eff_touch_mode,
                    client_type=eff_client_type,
                    auto_reconnect=eff_auto_reconnect,
                    worker=WorkerInfo(),
                )
            )
            self._instances[resolved_id] = record

        # Immediate non-blocking BUSY check when another connect is already in flight.
        if record.connecting:
            raise MaacpError(
                ErrorCode.BUSY,
                f"Instance {resolved_id!r} is currently connecting",
                details={"instance_id": resolved_id, "op": "connect"},
                hint="请等待当前 instance_connect 完成",
            )

        if record.info.state == InstanceState.RUNNING:
            details: dict[str, Any] = {"instance_id": resolved_id}
            if record.info.run is not None:
                details["run_id"] = record.info.run.run_id
            raise MaacpError(
                ErrorCode.BUSY,
                f"Instance {resolved_id!r} is currently Running",
                details=details,
                hint="调用 run_wait 等待或 run_stop 停止当前任务",
            )

        # Cancel any scheduled auto-reconnect since user initiated an explicit connect.
        self._cancel_reconnect_task(record)

        params = ConnectParams(
            address=clean_address,
            instance_id=resolved_id,
            adb_path=adb_path,
            config=eff_config,
            touch_mode=eff_touch_mode,
            client_type=eff_client_type,
            extras=parsed_extras,
            deployment_with_pause=eff_deploy_pause,
            adb_lite=eff_adb_lite,
            kill_adb_on_exit=eff_kill_adb,
            auto_reconnect=eff_auto_reconnect,
            timeout_s=float(timeout_s),
            backend=backend if backend is not None else self._default_backend,
            extra_env=extra_env if extra_env is not None else self._extra_worker_env,
        )

        record.connecting = True
        try:
            async with record.lock:
                # Re-evaluate state under lock.
                if record.info.state == InstanceState.RUNNING:
                    details = {"instance_id": resolved_id}
                    if record.info.run is not None:
                        details["run_id"] = record.info.run.run_id
                    raise MaacpError(
                        ErrorCode.BUSY,
                        f"Instance {resolved_id!r} is currently Running",
                        details=details,
                        hint="调用 run_wait 等待或 run_stop 停止当前任务",
                    )

                if record.info.state == InstanceState.IDLE:
                    if record.info.address == clean_address:
                        # Idempotent connect to the same instance_id & address (MCP_SPEC §2.2).
                        return self._build_connect_response(record)
                    raise MaacpError(
                        ErrorCode.INSTANCE_EXISTS,
                        f"Instance {resolved_id!r} is already connected to "
                        f"{record.info.address!r}",
                        details={
                            "instance_id": resolved_id,
                            "existing_address": record.info.address,
                            "requested_address": clean_address,
                        },
                        hint="请使用不同的 instance_id 或先调用 instance_disconnect 断开现有连接",
                    )

                record.generation += 1
                await self._connect_locked(record, params, is_auto_reconnect=False)
                return self._build_connect_response(record)
        finally:
            record.connecting = False

    async def _connect_locked(
        self,
        record: _InstanceRecord,
        params: ConnectParams,
        *,
        is_auto_reconnect: bool,
    ) -> None:
        """Spawn worker and run hello/init/create/options/connect under `record.lock`."""
        eff_backend = params.backend
        fake_mode = _is_fake_backend(eff_backend)

        # Resolve ADB path
        if params.adb_path is not None and params.adb_path.strip():
            resolved_adb = params.adb_path.strip()
        else:
            try:
                resolved_adb = self._adb_helper.locate().path
            except MaacpError as exc:
                if fake_mode and exc.code == ErrorCode.ADB_NOT_FOUND:
                    resolved_adb = "adb"
                else:
                    raise

        # Resolve Core lib dir (required for ctypes backend; optional for fake backend)
        core_lib_dir = self._resolve_core_lib_dir()
        if not fake_mode and core_lib_dir is None:
            raise MaacpError(
                ErrorCode.CORE_NOT_INSTALLED,
                "MaaCore is not installed; cannot start worker",
                details={"instance_id": params.instance_id},
                hint="请先运行 `maacp install` 安装 MaaCore 或设置 MAACP_CORE_DIR",
            )

        resource_dirs = self._resolve_resource_dirs(client_type=params.client_type)
        static_options = _parse_ocr_static_options(self._settings.core.ocr)
        user_dir = self._paths.core_user_dir(params.instance_id)
        user_dir.mkdir(parents=True, exist_ok=True)

        # Shut down any leftover handle before spawning a new one.
        if record.handle is not None:
            old_handle = record.handle
            record.handle = None
            await old_handle.shutdown(graceful=False, wait_timeout_s=2.0)

        # Wire callbacks referencing the specific handle object so stale handles are ignored.
        handle_ref: list[WorkerHandle | None] = [None]

        def _on_event(frame: EventFrame) -> None:
            h = handle_ref[0]
            if h is not None:
                self._handle_worker_event(params.instance_id, h, frame)

        def _on_crash(crash_info: WorkerCrashInfo) -> None:
            h = handle_ref[0]
            if h is not None:
                self._schedule_bg(self._handle_worker_crash(params.instance_id, h, crash_info))

        handle = await self._supervisor.spawn(
            params.instance_id,
            core_lib_dir=core_lib_dir,
            backend=eff_backend,
            extra_env=params.extra_env,
            on_event=_on_event,
            on_crash=_on_crash,
            connect_timeout_s=min(15.0, params.timeout_s),
        )
        handle_ref[0] = handle
        record.handle = handle
        record.info.address = params.address
        record.info.adb_path = resolved_adb
        record.info.config = params.config
        record.info.touch_mode = params.touch_mode
        record.info.client_type = params.client_type
        record.info.auto_reconnect = params.auto_reconnect
        record.info.worker.pid = handle.pid
        record.last_connect_params = params

        try:
            hello_res = await handle.hello(timeout_s=min(10.0, params.timeout_s))
            await handle.init(
                InitArgs(
                    user_dir=str(user_dir),
                    resource_dirs=resource_dirs,
                    static_options=static_options,
                ),
                timeout_s=min(30.0, params.timeout_s),
            )
            await handle.create(timeout_s=min(15.0, params.timeout_s))
            await handle.set_instance_options(
                {
                    "TouchMode": params.touch_mode,
                    "DeploymentWithPause": "1" if params.deployment_with_pause else "0",
                    "AdbLiteEnabled": "1" if params.adb_lite else "0",
                    "KillAdbOnExit": "1" if params.kill_adb_on_exit else "0",
                    "ClientType": params.client_type,
                },
                timeout_s=min(15.0, params.timeout_s),
            )
            conn_res = await handle.connect(
                ConnectArgs(
                    adb_path=resolved_adb,
                    address=params.address,
                    config=params.config,
                    extras=params.extras,
                    timeout_s=params.timeout_s,
                )
            )
        except MaacpError as exc:
            record.handle = None
            await handle.shutdown(graceful=False, wait_timeout_s=2.0)
            record.info.state = InstanceState.DISCONNECTED
            if not is_auto_reconnect:
                record.info.disconnected_reason = DisconnectReason.CONNECT_FAILED
            record.info.worker.pid = None
            record.info.run = None

            if exc.code == ErrorCode.CONNECT_FAILED:
                enriched = dict(exc.details or {})
                reason = str(enriched.get("reason") or enriched.get("what") or "ConnectFailed")
                enriched.setdefault("what", reason)
                enriched.setdefault("why", str(enriched.get("why") or reason))
                raise MaacpError(
                    ErrorCode.CONNECT_FAILED,
                    exc.message,
                    details=enriched,
                    hint=exc.hint
                    or "检查设备地址、ADB 状态及分辨率是否受支持（至少 720p 且 16:9）",
                ) from exc
            raise
        except Exception as exc:
            record.handle = None
            await handle.shutdown(graceful=False, wait_timeout_s=2.0)
            record.info.state = InstanceState.DISCONNECTED
            if not is_auto_reconnect:
                record.info.disconnected_reason = DisconnectReason.CONNECT_FAILED
            record.info.worker.pid = None
            record.info.run = None
            raise MaacpError(
                ErrorCode.CONNECT_FAILED,
                f"Failed to connect instance {params.instance_id!r}: {exc}",
                details={"what": "ConnectFailed", "why": str(exc), "address": params.address},
            ) from exc

        # Update CoordMapper with core frame & device resolution (ARCHITECTURE.md §4.5).
        if conn_res.core_frame is not None:
            record.coords.update_core_frame(conn_res.core_frame.w, conn_res.core_frame.h)
        if conn_res.resolution is not None:
            record.coords.update_device_resolution(conn_res.resolution.w, conn_res.resolution.h)
        elif not fake_mode:
            # Fallback to `adb shell wm size` swapped to landscape if Core omitted resolution.
            with contextlib.suppress(Exception):
                wm_res = await self._adb_helper.wm_size(
                    params.address,
                    landscape=True,
                    adb_path=resolved_adb,
                    timeout_s=5.0,
                )
                record.coords.update_device_resolution(wm_res.w, wm_res.h)

        record.coords.reset_screenshot_size()
        check = record.coords.self_check()
        logger.info(
            "Instance %s connected (pid=%s, uuid=%s, coords=%s)",
            params.instance_id,
            handle.pid,
            conn_res.uuid,
            check,
        )

        record.info.state = InstanceState.IDLE
        record.info.uuid = conn_res.uuid or None
        record.info.resolution = conn_res.resolution or record.coords.device_resolution
        record.info.core_frame = conn_res.core_frame or record.coords.core_frame
        record.info.screencap_method = conn_res.screencap_method
        record.info.screencap_cost_ms = conn_res.screencap_cost_ms
        record.info.touch_mode = conn_res.touch_mode or params.touch_mode
        record.info.core_version = hello_res.core_version
        record.info.resource_version = self._read_resource_version()
        record.info.disconnected_reason = None
        record.info.worker.pid = handle.pid
        record.info.worker.stale = False
        record.info.run = None
        record.run_started_mono = None
        record.latest_screenshot = None

    def _build_connect_response(self, record: _InstanceRecord) -> dict[str, Any]:
        info = record.snapshot_info()
        warnings: list[WarningDict] = []
        if info.worker.stale:
            warnings.append(
                make_warning(
                    WarningCode.CORE_STALE,
                    "Worker is still running an older Core/Resource version; "
                    "disconnect and reconnect or restart stale workers to apply updates",
                )
            )
        return {
            "ok": True,
            "instance_id": info.instance_id,
            "state": info.state.value,
            "address": info.address,
            "uuid": info.uuid,
            "resolution": info.resolution.to_dict() if info.resolution is not None else None,
            "core_frame": info.core_frame.to_dict() if info.core_frame is not None else None,
            "screencap": {
                "method": info.screencap_method,
                "cost_ms": info.screencap_cost_ms,
            },
            "touch_mode": info.touch_mode,
            "config": info.config,
            "client_type": info.client_type,
            "core_version": info.core_version,
            "resource_version": info.resource_version,
            "worker_pid": info.worker.pid,
            "warnings": warnings,
        }

    async def disconnect(
        self,
        instance_id: str,
        *,
        force: bool = False,
        forget: bool = False,
    ) -> dict[str, Any]:
        """Disconnect an instance, optionally force-stopping an active run or forgetting it."""
        record = self._require_record(instance_id)

        if record.connecting and not force:
            raise MaacpError(
                ErrorCode.BUSY,
                f"Instance {instance_id!r} is currently connecting",
                details={"instance_id": instance_id, "op": "connect"},
            )

        self._cancel_reconnect_task(record)

        stopped_run_id: str | None = None
        async with record.lock:
            if record.info.state == InstanceState.RUNNING:
                active_run_id = record.info.run.run_id if record.info.run is not None else None
                if not force:
                    details: dict[str, Any] = {"instance_id": instance_id}
                    if active_run_id is not None:
                        details["run_id"] = active_run_id
                    raise MaacpError(
                        ErrorCode.BUSY,
                        f"Instance {instance_id!r} is Running; "
                        "pass force=true to stop and disconnect",
                        details=details,
                        hint="调用 run_stop 停止任务，或传入 force=true 强制断开",
                    )

                stopped_run_id = active_run_id
                if stopped_run_id is not None and self._run_stopper is not None:
                    with contextlib.suppress(Exception):
                        await self._run_stopper(stopped_run_id, 10.0)
                elif record.handle is not None and record.handle.is_alive:
                    with contextlib.suppress(Exception):
                        await record.handle.stop(timeout_s=5.0)

            record.generation += 1
            handle = record.handle
            record.handle = None
            if handle is not None:
                await handle.shutdown(graceful=True, destroy_timeout_s=5.0, wait_timeout_s=5.0)
                self._supervisor.unregister(instance_id, handle)

            record.info.state = InstanceState.DISCONNECTED
            record.info.disconnected_reason = DisconnectReason.USER
            record.info.run = None
            record.run_started_mono = None
            record.info.worker.pid = None
            record.info.worker.stale = False
            record.latest_screenshot = None

            if forget:
                self._instances.pop(instance_id, None)

        payload: dict[str, Any] = {
            "ok": True,
            "instance_id": instance_id,
            "state": InstanceState.DISCONNECTED.value,
        }
        if stopped_run_id is not None:
            payload["stopped_run_id"] = stopped_run_id
        return payload

    async def status(self, *, instance_id: str | None = None) -> dict[str, Any]:
        """Return Core status and instance status list per MCP_SPEC.md §2.4."""
        if instance_id is not None:
            instances = [self.get(instance_id).to_status_dict()]
        else:
            instances = [rec.snapshot_info().to_status_dict() for rec in self._instances.values()]
        return {
            "ok": True,
            "core": self._get_core_status_summary(),
            "instances": instances,
        }

    # -- RunManager hooks ---------------------------------------------------

    async def begin_run(
        self,
        instance_id: str,
        *,
        run_id: str,
        task_type: str,
        started_at: str | None = None,
    ) -> WorkerHandle:
        """Atomically transition an `Idle` instance to `Running` and return its `WorkerHandle`."""
        record = self._require_record(instance_id)

        if record.connecting:
            raise MaacpError(
                ErrorCode.BUSY,
                f"Instance {instance_id!r} is currently connecting",
                details={"instance_id": instance_id, "op": "connect"},
            )

        async with record.lock:
            if record.info.state == InstanceState.DISCONNECTED or record.handle is None:
                raise MaacpError(
                    ErrorCode.NOT_CONNECTED,
                    f"Instance {instance_id!r} is not connected",
                    details={"instance_id": instance_id, "state": record.info.state.value},
                    hint="先调用 instance_connect 连接设备",
                )
            if record.info.state == InstanceState.RUNNING:
                details: dict[str, Any] = {"instance_id": instance_id}
                if record.info.run is not None:
                    details["run_id"] = record.info.run.run_id
                raise MaacpError(
                    ErrorCode.BUSY,
                    f"Instance {instance_id!r} is already running "
                    f"{record.info.run.type if record.info.run else 'a task'}",
                    details=details,
                    hint="调用 run_wait 等待或 run_stop 停止当前任务",
                )

            record.info.state = InstanceState.RUNNING
            record.info.run = ActiveRunInfo(
                run_id=run_id,
                type=task_type,
                started_at=started_at or utc_now_iso(),
                elapsed_s=0.0,
            )
            record.run_started_mono = time.monotonic()
            return record.handle

    async def end_run(
        self,
        instance_id: str,
        *,
        run_id: str | None = None,
    ) -> None:
        """Transition a `Running` instance back to `Idle` when its active run finishes."""
        record = self._instances.get(instance_id)
        if record is None:
            return
        async with record.lock:
            if (
                run_id is not None
                and record.info.run is not None
                and record.info.run.run_id != run_id
            ):
                return
            record.info.run = None
            record.run_started_mono = None
            if record.info.state == InstanceState.RUNNING:
                record.info.state = InstanceState.IDLE

    async def send_worker_op(
        self,
        instance_id: str,
        op: WorkerOp | str,
        args: dict[str, Any] | None = None,
        *,
        timeout_s: float = 30.0,
        raise_on_error: bool = True,
    ) -> ResponseFrame:
        """Forward a worker IPC op to the active worker of `instance_id`."""
        handle = self.get_worker(instance_id)
        if raise_on_error:
            result, blob = await handle.call(op, args, timeout_s=timeout_s)
            return ResponseFrame.success(0, result, blob_data=blob)
        return await handle.send_request(op, args, timeout_s=timeout_s)

    # -- device_control & screenshot wiring ---------------------------------

    async def device_control_result(
        self,
        instance_id: str,
        commands: str,
        *,
        coord_space: str = "screenshot",
        screenshot_after: bool = False,
        max_side: int | None = None,
        image_format: str = "jpeg",
        timeout_s: float = 55.0,
    ) -> DslExecutionResult:
        """Execute a `device_control` DSL batch via W3 `execute_dsl` + real worker & ADB."""
        record = self._require_record(instance_id)

        # Pre-validate params and parse full DSL before locking (zero execution on error).
        validated_space = validate_coord_space(coord_space)
        eff_max_side = (
            validate_max_side(max_side)
            if max_side is not None
            else self._settings.screenshot.max_side
        )
        validated_fmt = validate_image_format(image_format)
        parsed = parse_dsl(commands, screenshot_after=screenshot_after)

        if record.connecting:
            raise MaacpError(
                ErrorCode.BUSY,
                f"Instance {instance_id!r} is currently connecting",
                details={"instance_id": instance_id, "op": "connect"},
            )

        async with record.lock:
            state = record.info.state
            handle = record.handle
            if state == InstanceState.DISCONNECTED or handle is None:
                raise MaacpError(
                    ErrorCode.NOT_CONNECTED,
                    f"Instance {instance_id!r} is not connected",
                    details={"instance_id": instance_id, "state": state.value},
                    hint="先调用 instance_connect 连接设备",
                )

            active_run_id = record.info.run.run_id if record.info.run is not None else None
            if state == InstanceState.RUNNING and parsed.has_writes:
                details: dict[str, Any] = {"instance_id": instance_id}
                if active_run_id is not None:
                    details["run_id"] = active_run_id
                raise MaacpError(
                    ErrorCode.BUSY,
                    f"Instance {instance_id!r} is currently Running; write commands are rejected",
                    details=details,
                    hint=(
                        "实例运行中仅允许 screenshot 与 wait；"
                        "如需写入请先等待 run_wait 或调用 run_stop"
                    ),
                )

            address = record.info.address
            adb_path = record.info.adb_path

            async def _on_click(x: int, y: int) -> None:
                await handle.click(x, y)

            async def _on_swipe(x1: int, y1: int, x2: int, y2: int, duration_ms: int) -> None:
                await self._adb_helper.swipe(
                    address,
                    x1,
                    y1,
                    x2,
                    y2,
                    duration_ms,
                    adb_path=adb_path,
                )

            async def _on_key(key: str) -> None:
                await self._adb_helper.key_event(address, key, adb_path=adb_path)

            async def _on_type(text: str) -> None:
                await self._adb_helper.input_text(address, text, adb_path=adb_path)

            async def _on_back_to_home() -> None:
                await handle.back_to_home()

            async def _on_screencap(fresh: bool) -> bytes:
                _, raw_bytes = await handle.screencap(fresh=fresh)
                return raw_bytes

            driver = CallbackDeviceDriver(
                on_click=_on_click,
                on_swipe=_on_swipe,
                on_key_event=_on_key,
                on_input_text=_on_type,
                on_back_to_home=_on_back_to_home,
                on_screencap=_on_screencap,
            )

            dsl_result = await execute_dsl(
                parsed,
                driver=driver,
                coords=record.coords,
                instance_id=instance_id,
                instance_state=state,
                active_run_id=active_run_id,
                coord_space=validated_space,
                screenshot_after=screenshot_after,
                max_side=eff_max_side,
                default_max_side=self._settings.screenshot.max_side,
                image_format=validated_fmt,
                jpeg_quality=self._settings.screenshot.quality,
                timeout_s=timeout_s,
            )

            if dsl_result.last_frame is not None:
                record.info.last_frame = dsl_result.last_frame
            if dsl_result.images:
                record.latest_screenshot = dsl_result.images[-1]
            record.info.core_frame = record.coords.core_frame

            return dsl_result

    async def device_control(
        self,
        instance_id: str,
        commands: str,
        *,
        coord_space: str = "screenshot",
        screenshot_after: bool = False,
        max_side: int | None = None,
        image_format: str = "jpeg",
    ) -> dict[str, Any]:
        """Execute `device_control` DSL and return structured dict (satisfies protocol)."""
        res = await self.device_control_result(
            instance_id,
            commands,
            coord_space=coord_space,
            screenshot_after=screenshot_after,
            max_side=max_side,
            image_format=image_format,
        )
        payload = res.to_payload()
        out: dict[str, Any] = {
            **payload,
            "log_lines": list(res.log_lines),
            "images": list(res.images),
            "payload": payload,
            "result": res,
        }
        return out

    async def get_latest_screenshot(self, instance_id: str) -> tuple[bytes, str]:
        """Return the latest encoded screenshot `(bytes, mime_type)` for `instance_id`."""
        record = self._require_record(instance_id)
        if record.latest_screenshot is not None:
            return record.latest_screenshot

        async with record.lock:
            if record.latest_screenshot is not None:
                return record.latest_screenshot
            if record.handle is None or record.info.state == InstanceState.DISCONNECTED:
                raise MaacpError(
                    ErrorCode.NOT_CONNECTED,
                    f"Instance {instance_id!r} is not connected",
                    details={"instance_id": instance_id, "state": record.info.state.value},
                )
            fresh = record.info.state != InstanceState.RUNNING
            _, raw_png = await record.handle.screencap(fresh=fresh)
            img_bytes, mime, out_w, out_h = encode_screenshot(
                raw_png,
                max_side=self._settings.screenshot.max_side,
                image_format=self._settings.screenshot.format,
                quality=self._settings.screenshot.quality,
            )
            record.coords.update_screenshot_size(out_w, out_h)
            dev_size = record.coords.device_resolution
            record.info.last_frame = FrameInfo(
                w=out_w,
                h=out_h,
                ts=utc_now_iso(),
                core_w=record.coords.core_frame.w,
                core_h=record.coords.core_frame.h,
                device_w=dev_size.w if dev_size is not None else None,
                device_h=dev_size.h if dev_size is not None else None,
                cached=not fresh,
                mime=mime,
            )
            record.latest_screenshot = (img_bytes, mime)
            return record.latest_screenshot

    # -- Stale worker management & shutdown ---------------------------------

    def mark_all_stale(self) -> None:
        """Mark all currently active workers as stale after Core/Resource update."""
        for rec in self._instances.values():
            if rec.handle is not None or rec.info.state != InstanceState.DISCONNECTED:
                rec.info.worker.stale = True

    async def restart_stale_workers(self) -> dict[str, Any]:
        """Restart all stale `Idle` workers using their saved connection parameters."""
        restarted: list[str] = []
        skipped_running: list[str] = []
        failed: dict[str, str] = {}

        for instance_id, record in list(self._instances.items()):
            if not record.info.worker.stale:
                continue
            if record.info.state == InstanceState.RUNNING:
                skipped_running.append(instance_id)
                continue
            if record.info.state != InstanceState.IDLE or record.last_connect_params is None:
                continue

            params = record.last_connect_params
            try:
                async with record.lock:
                    if not record.info.worker.stale or record.info.state != InstanceState.IDLE:
                        continue
                    record.generation += 1
                    old_handle = record.handle
                    record.handle = None
                    if old_handle is not None:
                        await old_handle.shutdown(
                            graceful=True,
                            destroy_timeout_s=5.0,
                            wait_timeout_s=5.0,
                        )
                    await self._connect_locked(record, params, is_auto_reconnect=False)
                    record.info.worker.restarts += 1
                restarted.append(instance_id)
            except Exception as exc:
                logger.warning(
                    "Failed to restart stale worker for instance %s: %s",
                    instance_id,
                    exc,
                )
                failed[instance_id] = str(exc)

        return {
            "restarted": restarted,
            "skipped_running": skipped_running,
            "failed": failed,
        }

    async def shutdown_all(self, *, timeout_s: float = 30.0) -> None:
        """Gracefully stop running tasks, destroy all workers, and close supervisor."""
        self._shutting_down = True

        # 1. Cancel pending auto-reconnect tasks immediately.
        for rec in self._instances.values():
            self._cancel_reconnect_task(rec)

        stop_budget = max(1.0, float(timeout_s) * 0.5)
        destroy_budget = max(1.0, min(5.0, float(timeout_s) * 0.5))

        # 2. Stop all Running instances concurrently (ARCHITECTURE.md §2.7).
        running_stops: list[Awaitable[Any]] = []
        for rec in self._instances.values():
            if rec.info.state == InstanceState.RUNNING:
                if rec.info.run is not None and self._run_stopper is not None:
                    running_stops.append(self._run_stopper(rec.info.run.run_id, stop_budget))
                elif rec.handle is not None and rec.handle.is_alive:
                    running_stops.append(rec.handle.stop(timeout_s=stop_budget))
        if running_stops:
            await asyncio.gather(*running_stops, return_exceptions=True)

        # 3. Gracefully destroy all worker handles concurrently.
        handles: list[WorkerHandle] = []
        for rec in self._instances.values():
            rec.generation += 1
            if rec.handle is not None:
                handles.append(rec.handle)
                rec.handle = None
            rec.info.state = InstanceState.DISCONNECTED
            rec.info.disconnected_reason = DisconnectReason.USER
            rec.info.run = None
            rec.run_started_mono = None
            rec.info.worker.pid = None
            rec.info.worker.stale = False

        if handles:
            await asyncio.gather(
                *(
                    h.shutdown(
                        graceful=True,
                        destroy_timeout_s=destroy_budget,
                        wait_timeout_s=destroy_budget,
                    )
                    for h in handles
                ),
                return_exceptions=True,
            )

        # 4. Wait briefly for background cleanup tasks and close supervisor/Job Object.
        if self._bg_tasks:
            for task in list(self._bg_tasks):
                if not task.done():
                    task.cancel()
            await asyncio.gather(*list(self._bg_tasks), return_exceptions=True)
            self._bg_tasks.clear()

        await self._supervisor.shutdown_all(graceful=False, timeout_s=destroy_budget)

    # -- Event & crash handling ---------------------------------------------

    def _schedule_bg(self, coro: Awaitable[Any]) -> asyncio.Task[Any]:
        task = asyncio.create_task(self._run_bg_coro(coro))
        self._bg_tasks.add(task)
        task.add_done_callback(self._bg_tasks.discard)
        return task

    @staticmethod
    async def _run_bg_coro(coro: Awaitable[Any]) -> None:
        try:
            await coro
        except asyncio.CancelledError:
            return
        except Exception:
            logger.exception("Unhandled error in InstanceManager background task")

    def _cancel_reconnect_task(self, record: _InstanceRecord) -> None:
        task = record.reconnect_task
        record.reconnect_task = None
        if task is not None and not task.done() and task is not asyncio.current_task():
            task.cancel()

    def _notify_event_listeners(self, instance_id: str, frame: EventFrame) -> None:
        for target_id, cb in list(self._event_listeners):
            if target_id is not None and target_id != instance_id:
                continue
            try:
                res = cb(instance_id, frame)
                if inspect.isawaitable(res):
                    self._schedule_bg(res)
            except Exception:
                logger.exception(
                    "Error in instance event listener for %s (seq=%d msg=%d)",
                    instance_id,
                    frame.seq,
                    frame.msg,
                )

    def _notify_lifecycle_listeners(
        self,
        instance_id: str,
        reason: DisconnectReason,
        details: dict[str, Any],
    ) -> None:
        for target_id, cb in list(self._lifecycle_listeners):
            if target_id is not None and target_id != instance_id:
                continue
            try:
                res = cb(instance_id, reason, details)
                if inspect.isawaitable(res):
                    self._schedule_bg(res)
            except Exception:
                logger.exception(
                    "Error in instance lifecycle listener for %s (reason=%s)",
                    instance_id,
                    reason.value,
                )

    def _handle_worker_event(
        self,
        instance_id: str,
        handle: WorkerHandle,
        frame: EventFrame,
    ) -> None:
        record = self._instances.get(instance_id)
        if record is None or record.handle is not handle:
            return

        # Always forward raw event frames first so RunManager sees them in order.
        self._notify_event_listeners(instance_id, frame)

        if frame.msg != int(AsstMsg.ConnectionInfo):
            return

        what = str(frame.details.get("what", ""))
        if what == "ResolutionGot":
            size = _extract_size_from_details(frame.details)
            if size is not None:
                record.coords.update_device_resolution(size.w, size.h)
                record.info.resolution = size
            return

        if what in {"Disconnect", "ScreencapFailed", "ResolutionChanged"}:
            if record.connecting:
                # Handled synchronously by connect().
                return
            reason = (
                DisconnectReason.RESOLUTION_CHANGED
                if what == "ResolutionChanged"
                else DisconnectReason.DEVICE_DISCONNECTED
            )
            self._schedule_bg(
                self._handle_device_disconnect(instance_id, handle, reason, what, frame.details)
            )

    async def _handle_device_disconnect(
        self,
        instance_id: str,
        handle: WorkerHandle,
        reason: DisconnectReason,
        what: str,
        details: dict[str, Any],
    ) -> None:
        record = self._instances.get(instance_id)
        if record is None or record.handle is not handle:
            return

        prev_run_id: str | None = None
        async with record.lock:
            if record.handle is not handle:
                return
            record.generation += 1
            record.handle = None
            prev_run_id = record.info.run.run_id if record.info.run is not None else None
            record.info.state = InstanceState.DISCONNECTED
            record.info.disconnected_reason = reason
            record.info.run = None
            record.run_started_mono = None
            record.info.worker.pid = None
            record.info.worker.stale = False

        self._notify_lifecycle_listeners(
            instance_id,
            reason,
            {"what": what, "details": dict(details), "run_id": prev_run_id},
        )

        # Cleanly terminate the disconnected worker handle so it does not trigger CORE_CRASHED.
        with contextlib.suppress(Exception):
            await handle.shutdown(graceful=True, destroy_timeout_s=3.0, wait_timeout_s=3.0)
            self._supervisor.unregister(instance_id, handle)

    async def _handle_worker_crash(
        self,
        instance_id: str,
        handle: WorkerHandle,
        crash_info: WorkerCrashInfo,
    ) -> None:
        if self._shutting_down:
            return
        record = self._instances.get(instance_id)
        if record is None or record.handle is not handle:
            return

        crashed_run_id: str | None = None
        should_reconnect = False
        expected_generation = 0

        async with record.lock:
            if record.handle is not handle or self._shutting_down:
                return
            record.generation += 1
            expected_generation = record.generation
            record.handle = None
            self._supervisor.unregister(instance_id, handle)

            crashed_run_id = record.info.run.run_id if record.info.run is not None else None
            record.info.state = InstanceState.DISCONNECTED
            record.info.disconnected_reason = DisconnectReason.CORE_CRASHED
            record.info.run = None
            record.run_started_mono = None
            record.info.worker.pid = None
            record.info.worker.stale = False

            # Check 10-minute sliding window circuit breaker (max 3 auto-reconnects).
            now = self._clock_fn()
            cutoff = now - self._auto_reconnect_window_s
            while record.reconnect_timestamps and record.reconnect_timestamps[0] < cutoff:
                record.reconnect_timestamps.popleft()

            if (
                record.info.auto_reconnect
                and record.last_connect_params is not None
                and len(record.reconnect_timestamps) < self._auto_reconnect_max_attempts
            ):
                record.reconnect_timestamps.append(now)
                should_reconnect = True
            elif record.info.auto_reconnect and record.last_connect_params is not None:
                logger.warning(
                    "Auto-reconnect circuit breaker open for instance %s "
                    "(%d attempts in %.0fs window); staying Disconnected(CORE_CRASHED)",
                    instance_id,
                    len(record.reconnect_timestamps),
                    self._auto_reconnect_window_s,
                )

        self._notify_lifecycle_listeners(
            instance_id,
            DisconnectReason.CORE_CRASHED,
            {
                "exit_code": crash_info.exit_code,
                "crash_reason": crash_info.reason.value,
                "message": crash_info.message,
                "pid": crash_info.pid,
                "run_id": crashed_run_id,
                "auto_reconnect_scheduled": should_reconnect,
            },
        )

        if should_reconnect and not self._shutting_down:
            task = asyncio.create_task(
                self._auto_reconnect_worker(instance_id, expected_generation),
                name=f"maacp-auto-reconnect-{instance_id}",
            )
            record.reconnect_task = task
            self._bg_tasks.add(task)
            task.add_done_callback(self._bg_tasks.discard)

    async def _auto_reconnect_worker(
        self,
        instance_id: str,
        expected_generation: int,
    ) -> None:
        try:
            if self._auto_reconnect_backoff_s > 0:
                await asyncio.sleep(self._auto_reconnect_backoff_s)
            if self._shutting_down:
                return
            record = self._instances.get(instance_id)
            if record is None or record.last_connect_params is None:
                return

            async with record.lock:
                if (
                    self._shutting_down
                    or record.generation != expected_generation
                    or record.info.state != InstanceState.DISCONNECTED
                    or record.info.disconnected_reason != DisconnectReason.CORE_CRASHED
                    or not record.info.auto_reconnect
                ):
                    return

                params = record.last_connect_params
                logger.info(
                    "Auto-reconnecting worker for instance %s (attempt %d/%d in window)",
                    instance_id,
                    len(record.reconnect_timestamps),
                    self._auto_reconnect_max_attempts,
                )
                try:
                    await self._connect_locked(record, params, is_auto_reconnect=True)
                    record.info.worker.restarts += 1
                except Exception as exc:
                    logger.warning(
                        "Auto-reconnect failed for instance %s: %s",
                        instance_id,
                        exc,
                    )
                    record.info.state = InstanceState.DISCONNECTED
                    record.info.disconnected_reason = DisconnectReason.CORE_CRASHED
                    record.info.worker.pid = None
        except asyncio.CancelledError:
            return
        finally:
            record = self._instances.get(instance_id)
            if record is not None and record.reconnect_task is asyncio.current_task():
                record.reconnect_task = None


__all__ = [
    "AUTO_RECONNECT_BACKOFF_S",
    "AUTO_RECONNECT_MAX_ATTEMPTS",
    "AUTO_RECONNECT_WINDOW_S",
    "ConnectParams",
    "EventStream",
    "InstanceEventCallback",
    "InstanceLifecycleCallback",
    "InstanceManager",
    "RunStopCallback",
]
