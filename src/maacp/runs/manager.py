# SPDX-License-Identifier: AGPL-3.0-only
"""RunManager implementing task execution lifecycle, streaming wait, stop, and param updates.

Strictly aligned with MCP_SPEC.md §3.2, §4.1–§4.3, §5.2–§5.3 and ARCHITECTURE.md §3 / §9:
- `start`: instance/state checks -> validate -> prepare -> warnings (never blocks stone/gacha)
  -> dispatch -> synchronous completion within `wait_s` or async handle with `run_id` + `progress`.
- `wait`: `timeout_s=0` non-blocking poll, incremental `since_seq` cursor, `return_on_event`,
  `include_raw`, and 5s progress notifications.
- `stop`: triggers `AsstStop`, waits for terminal event, and returns collected `summary`.
- `update_params`: strictly enforces `runtime_mutable_fields` (`PARAM_NOT_MUTABLE`), deep-merges
  nested dicts (replacing arrays), validates full merged params, and dispatches FULL merged
  parameters to MaaCore (`AsstSetTaskParams` resets omitted fields to defaults!).
- Automatic error screenshot capture (up to 5 PNGs per run, `maa://run/<id>/screenshot/<n>`).
"""

from __future__ import annotations

import asyncio
import contextlib
import copy
import inspect
import logging
import time
from collections.abc import Callable, Collection, Mapping
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any, Protocol, runtime_checkable

from maacp.config import Settings
from maacp.core.enums import AsstMsg
from maacp.errors import ErrorCode, MaacpError, WarningCode, WarningDict, make_warning
from maacp.instance.state import ActiveRunInfo, InstanceInfo, InstanceState
from maacp.paths import Paths
from maacp.runs.events import (
    CommonEventState,
    EventCompressor,
    map_common_event,
    truncate_json_value,
)
from maacp.runs.store import MAX_FAILURE_SCREENSHOTS, TERMINAL_RUN_STATES, RunStore
from maacp.store.refs import RefStore
from maacp.tasks.base import (
    EventParser,
    PrepareContext,
    PreparedTask,
    SemanticEvent,
    TaskRegistryProtocol,
    TaskSpec,
)
from maacp.tasks.key_tasks import (
    KeyTaskValidationResult,
    all_key_task_prefixes,
    validate_key_tasks,
)
from maacp.util.platform import format_iso_utc, parse_iso_utc, utc_now
from maacp.util.ulid import new_prefixed_id
from maacp.worker.backend import CoreBackend
from maacp.worker.protocol import RunArgs, ScreencapArgs, SetParamsArgs

logger = logging.getLogger(__name__)

MAX_WAIT_TIMEOUT_S = 55.0
DEFAULT_PROGRESS_INTERVAL_S = 5.0


def deep_merge_params(
    base: Mapping[str, Any],
    patch: Mapping[str, Any],
    *,
    replace_keys: Collection[str] = (),
) -> dict[str, Any]:
    """Deep-merge nested dicts; replace lists/scalars and `replace_keys` whole (MCP_SPEC §4.3)."""
    replace_set = set(replace_keys) if replace_keys else set()
    merged: dict[str, Any] = copy.deepcopy(dict(base))
    for key, value in patch.items():
        if (
            key not in replace_set
            and isinstance(value, Mapping)
            and isinstance(merged.get(key), dict)
        ):
            merged[key] = deep_merge_params(merged[key], value)
        else:
            merged[key] = copy.deepcopy(value)
    return merged


def _format_event_ts(ts_float: float | None) -> str:
    if ts_float is None:
        return format_iso_utc(utc_now(), timespec="milliseconds")
    dt = datetime.fromtimestamp(ts_float, tz=utc_now().tzinfo)
    return format_iso_utc(dt, timespec="milliseconds")


async def _invoke_progress_cb(progress_cb: Any, event_count: int, message: str) -> None:
    if progress_cb is None:
        return
    try:
        res = progress_cb(event_count, message)
        if inspect.isawaitable(res):
            await res
    except Exception:
        logger.debug("Ignoring error from progress_cb", exc_info=True)


@runtime_checkable
class RunDriverProtocol(Protocol):
    """Execution bridge decoupling `RunManager` from W2 `InstanceManager` / worker IPC."""

    def get_instance(self, instance_id: str) -> InstanceInfo:
        """Return `InstanceInfo` for `instance_id` or raise `INSTANCE_NOT_FOUND`."""
        ...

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
        """Transition instance to `Running`, dispatch task to worker, and return `task_id`."""
        ...

    async def set_task_params(
        self,
        instance_id: str,
        *,
        task_id: int,
        params: dict[str, Any],
    ) -> bool:
        """Dispatch full merged parameters via `AsstSetTaskParams`."""
        ...

    async def stop_task(self, instance_id: str) -> None:
        """Send `AsstStop` to the active worker for `instance_id`."""
        ...

    async def capture_cached_screenshot(self, instance_id: str) -> bytes | None:
        """Capture cached PNG frame (`fresh=False`) without contending with running task."""
        ...

    def mark_run_finished(
        self,
        instance_id: str,
        run_id: str,
        *,
        state: str,
        latest_refs: dict[str, str] | None = None,
    ) -> None:
        """Transition instance back to `Idle` (unless disconnected/crashed) and update refs."""
        ...


class CoreBackendRunDriver:
    """In-process `RunDriverProtocol` backed by `CoreBackend` instances (for tests & standalone)."""

    def __init__(self) -> None:
        self._instances: dict[str, InstanceInfo] = {}
        self._backends: dict[str, CoreBackend] = {}

    def register_instance(
        self,
        info: InstanceInfo,
        backend: CoreBackend,
    ) -> None:
        self._instances[info.instance_id] = info
        self._backends[info.instance_id] = backend

    def get_backend(self, instance_id: str) -> CoreBackend:
        backend = self._backends.get(instance_id)
        if backend is None:
            raise MaacpError(
                ErrorCode.INSTANCE_NOT_FOUND,
                f"Instance not found: {instance_id}",
                details={"instance_id": instance_id},
            )
        return backend

    def get_instance(self, instance_id: str) -> InstanceInfo:
        info = self._instances.get(instance_id)
        if info is None:
            raise MaacpError(
                ErrorCode.INSTANCE_NOT_FOUND,
                f"Instance not found: {instance_id}",
                details={"instance_id": instance_id},
            )
        return info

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
        info = self.get_instance(instance_id)
        backend = self.get_backend(instance_id)
        backend.set_event_callback(on_event)
        info.state = InstanceState.RUNNING
        info.run = ActiveRunInfo(
            run_id=run_id,
            type=task_type,
            started_at=started_at,
            elapsed_s=0.0,
        )
        try:
            res = await asyncio.to_thread(
                backend.run,
                RunArgs(type=core_type, params=dict(core_params)),
            )
        except Exception:
            info.state = InstanceState.IDLE
            info.run = None
            raise
        return res.task_id

    async def set_task_params(
        self,
        instance_id: str,
        *,
        task_id: int,
        params: dict[str, Any],
    ) -> bool:
        backend = self.get_backend(instance_id)
        try:
            await asyncio.to_thread(
                backend.set_params,
                SetParamsArgs(task_id=task_id, params=dict(params)),
            )
        except MaacpError as exc:
            if exc.code == ErrorCode.SET_PARAMS_FAILED:
                return False
            raise
        return True

    async def stop_task(self, instance_id: str) -> None:
        backend = self.get_backend(instance_id)
        await asyncio.to_thread(backend.stop)

    async def capture_cached_screenshot(self, instance_id: str) -> bytes | None:
        backend = self._backends.get(instance_id)
        if backend is None:
            return None
        try:
            _, png_bytes = await asyncio.to_thread(
                backend.screencap,
                ScreencapArgs(fresh=False),
            )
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
        info = self._instances.get(instance_id)
        if info is None:
            return
        if latest_refs:
            for key, val in latest_refs.items():
                if key in {"box_ref", "depot_ref"}:
                    info.latest_refs[key] = val
        if info.run is not None and info.run.run_id == run_id:
            info.run = None
        if state == "crashed":
            info.state = InstanceState.DISCONNECTED
        elif info.state == InstanceState.RUNNING:
            info.state = InstanceState.IDLE


@dataclass(slots=True)
class _ActiveRun:
    """In-memory runtime state for a single task execution."""

    run_id: str
    instance_id: str
    task_type: str
    spec: TaskSpec
    prepared: PreparedTask
    ctx: PrepareContext
    parser: EventParser
    common_state: CommonEventState
    compressor: EventCompressor
    started_at: str
    started_mono: float
    key_task_prefixes: tuple[str, ...]
    missing_key_tasks: set[str] = field(default_factory=set)
    warnings: list[WarningDict] = field(default_factory=list)
    effective_params: dict[str, Any] = field(default_factory=dict)
    core_params: dict[str, Any] = field(default_factory=dict)
    state: str = "running"
    ended_at: str | None = None
    ended_mono: float | None = None
    task_id: int | None = None
    stop_requested: bool = False
    summary: dict[str, Any] | None = None
    raw_seq: int = 0
    raw_events: list[dict[str, Any]] = field(default_factory=list)
    done_event: asyncio.Event = field(default_factory=asyncio.Event)
    change_event: asyncio.Event = field(default_factory=asyncio.Event)
    pending_screenshots: list[asyncio.Task[None]] = field(default_factory=list)
    screenshot_slots_reserved: int = 0
    finalizing: bool = False
    finalize_task: asyncio.Task[None] | None = None
    update_lock: asyncio.Lock = field(default_factory=asyncio.Lock)

    @property
    def is_done(self) -> bool:
        return self.state in TERMINAL_RUN_STATES and self.summary is not None

    @property
    def elapsed_s(self) -> float:
        end = self.ended_mono if self.ended_mono is not None else time.monotonic()
        return max(0.0, end - self.started_mono)

    def progress_snapshot(self) -> dict[str, Any]:
        snap = self.parser.progress()
        return dict(snap) if isinstance(snap, dict) else {}

    def last_event_text(self) -> str:
        evts = self.compressor.events
        return evts[-1].text if evts else f"{self.task_type} 运行中"


class RunManager:
    """Lifecycle manager for MAA task runs implementing `RunManagerProtocol`."""

    def __init__(
        self,
        *,
        driver: RunDriverProtocol,
        registry: TaskRegistryProtocol,
        store: RunStore,
        settings: Settings,
        paths: Paths,
        refs: RefStore | None = None,
        services: Any = None,
        key_task_validation: KeyTaskValidationResult | None = None,
        progress_interval_s: float = DEFAULT_PROGRESS_INTERVAL_S,
    ) -> None:
        self._driver = driver
        self._registry = registry
        self._store = store
        self._settings = settings
        self._paths = paths
        self._refs = refs
        self._services = services
        self._progress_interval_s = max(0.05, float(progress_interval_s))
        self._key_task_validation: KeyTaskValidationResult = (
            key_task_validation
            if key_task_validation is not None
            else validate_key_tasks(paths)
        )
        self._runs: dict[str, _ActiveRun] = {}
        self._active_by_instance: dict[str, str] = {}
        self._loop: asyncio.AbstractEventLoop | None = None

    @property
    def store(self) -> RunStore:
        return self._store

    @property
    def registry(self) -> TaskRegistryProtocol:
        return self._registry

    @property
    def key_task_validation(self) -> KeyTaskValidationResult:
        return self._key_task_validation

    def refresh_key_task_validation(self) -> KeyTaskValidationResult:
        """Re-scan installed MaaResource `tasks/**/*.json` for key-task existence."""
        self._key_task_validation = validate_key_tasks(self._paths)
        return self._key_task_validation

    # ------------------------------------------------------------------
    # RunManagerProtocol public methods
    # ------------------------------------------------------------------

    async def start(
        self,
        instance_id: str,
        task_type: str,
        params: dict[str, Any] | None = None,
        *,
        wait_s: float = 20.0,
        max_events: int = 50,
        progress_cb: Any = None,
    ) -> dict[str, Any]:
        """Validate, prepare, dispatch, and optionally wait up to `wait_s` for a task run."""
        self._loop = asyncio.get_running_loop()

        if wait_s < 0 or wait_s > MAX_WAIT_TIMEOUT_S:
            raise MaacpError(
                ErrorCode.SCHEMA_INVALID,
                f"wait_s must be within 0..{int(MAX_WAIT_TIMEOUT_S)}, got {wait_s}",
                details={"wait_s": wait_s},
            )
        if max_events < 1:
            raise MaacpError(
                ErrorCode.SCHEMA_INVALID,
                f"max_events must be >= 1, got {max_events}",
                details={"max_events": max_events},
            )

        # 1. Check instance exists, is connected, and is Idle
        info = self._driver.get_instance(instance_id)
        if info.state == InstanceState.DISCONNECTED:
            raise MaacpError(
                ErrorCode.NOT_CONNECTED,
                f"Instance {instance_id} is not connected",
                details={"instance_id": instance_id, "state": info.state.value},
                hint="请先调用 instance_connect 连接设备",
            )
        active_id = self._active_by_instance.get(instance_id)
        if info.state == InstanceState.RUNNING or active_id is not None:
            busy_run_id = active_id or (info.run.run_id if info.run is not None else None)
            raise MaacpError(
                ErrorCode.BUSY,
                f"Instance {instance_id} is already running a task",
                details={"instance_id": instance_id, "run_id": busy_run_id},
                hint="调用 run_wait 等待完成或调用 run_stop 停止当前任务",
            )

        # 2. Lookup TaskSpec, validate params, prepare Core payload & warnings
        spec = self._registry.get(task_type)
        raw_params = dict(params) if params is not None else {}
        validated = spec.validate(raw_params)

        ctx = PrepareContext(
            instance_id=instance_id,
            paths=self._paths,
            settings=self._settings,
            refs=self._refs,
            device_uuid=info.uuid,
            core_version=info.core_version,
            services=self._services,
        )
        prepared = spec.prepare(validated, ctx)

        warnings: list[WarningDict] = list(prepared.warnings)
        if info.worker.stale:
            warnings.append(
                make_warning(
                    WarningCode.CORE_STALE,
                    f"实例 {instance_id} 的 worker 仍在使用旧版 Core/资源，建议重启连接。",
                )
            )
        missing_groups = self._key_task_validation.missing_groups_for(spec.type)
        warnings.extend(self._key_task_validation.warnings_for_type(spec.type))

        # 3. Allocate run record & persist initial metadata
        run_id = new_prefixed_id("run_")
        started_at = format_iso_utc(utc_now(), timespec="milliseconds")
        started_mono = time.monotonic()

        run = _ActiveRun(
            run_id=run_id,
            instance_id=instance_id,
            task_type=spec.type,
            spec=spec,
            prepared=prepared,
            ctx=ctx,
            parser=spec.new_parser(),
            common_state=CommonEventState(taskchain=spec.type),
            compressor=EventCompressor(),
            started_at=started_at,
            started_mono=started_mono,
            key_task_prefixes=all_key_task_prefixes(spec.type),
            missing_key_tasks=missing_groups,
            warnings=warnings,
            effective_params=copy.deepcopy(prepared.effective_params),
            core_params=copy.deepcopy(prepared.core_params),
        )
        self._runs[run_id] = run
        self._active_by_instance[instance_id] = run_id
        self._store.create_run(
            run_id=run_id,
            instance_id=instance_id,
            task_type=spec.type,
            started_at=started_at,
            params=run.effective_params,
        )

        # 4. Dispatch to worker/backend
        def _on_event(msg: int, details: dict[str, Any], ts_float: float) -> None:
            self._schedule_event(run_id, msg, details, ts_float)

        def _on_crash(exit_code: int | None, reason: str) -> None:
            self._schedule_crash(run_id, exit_code, reason)

        try:
            task_id = await self._driver.start_task(
                instance_id,
                run_id=run_id,
                task_type=spec.type,
                core_type=prepared.core_type,
                core_params=dict(prepared.core_params),
                started_at=started_at,
                on_event=_on_event,
                on_crash=_on_crash,
            )
        except Exception:
            self._active_by_instance.pop(instance_id, None)
            self._runs.pop(run_id, None)
            self._cleanup_temp_files(prepared.temp_files)
            self._store.delete_run(run_id)
            raise

        run.task_id = task_id
        run.common_state.task_id = task_id

        # 5. Wait up to wait_s for completion
        if wait_s > 0 and not run.is_done:
            await self._wait_for_run(
                run,
                timeout_s=wait_s,
                since_seq=0,
                return_on_event=False,
                progress_cb=progress_cb,
            )

        return self._format_active_response(
            run,
            since_seq=0,
            max_events=max_events,
            include_raw=False,
        )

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
    ) -> dict[str, Any]:
        """Poll or long-poll a run for progress, events, or completion (MCP_SPEC.md §4.1)."""
        self._loop = asyncio.get_running_loop()

        if timeout_s < 0 or timeout_s > MAX_WAIT_TIMEOUT_S:
            raise MaacpError(
                ErrorCode.SCHEMA_INVALID,
                f"timeout_s must be within 0..{int(MAX_WAIT_TIMEOUT_S)}, got {timeout_s}",
                details={"timeout_s": timeout_s},
            )
        if since_seq < 0:
            raise MaacpError(
                ErrorCode.SCHEMA_INVALID,
                f"since_seq must be >= 0, got {since_seq}",
                details={"since_seq": since_seq},
            )
        if max_events < 1:
            raise MaacpError(
                ErrorCode.SCHEMA_INVALID,
                f"max_events must be >= 1, got {max_events}",
                details={"max_events": max_events},
            )

        run = self._runs.get(run_id)
        if run is None:
            return self._format_persisted_response(
                run_id,
                since_seq=since_seq,
                max_events=max_events,
                include_raw=include_raw,
            )

        if not run.is_done and timeout_s > 0:
            await self._wait_for_run(
                run,
                timeout_s=timeout_s,
                since_seq=since_seq,
                return_on_event=return_on_event,
                progress_cb=progress_cb,
            )

        return self._format_active_response(
            run,
            since_seq=since_seq,
            max_events=max_events,
            include_raw=include_raw,
        )

    async def stop(self, run_id: str, *, timeout_s: float = 15.0) -> dict[str, Any]:
        """Stop an active run via `AsstStop` and return collected summary (MCP_SPEC.md §4.2)."""
        self._loop = asyncio.get_running_loop()

        if timeout_s <= 0 or timeout_s > MAX_WAIT_TIMEOUT_S:
            raise MaacpError(
                ErrorCode.SCHEMA_INVALID,
                f"timeout_s must be within (0, {int(MAX_WAIT_TIMEOUT_S)}], got {timeout_s}",
                details={"timeout_s": timeout_s},
            )

        run = self._runs.get(run_id)
        if run is None:
            record = self._store.get_record(run_id)
            summary = self._store.load_summary(run_id)
            return {
                "ok": True,
                "run_id": record.run_id,
                "state": record.state,
                "summary": summary,
            }

        if run.is_done:
            return {
                "ok": True,
                "run_id": run.run_id,
                "state": run.state,
                "summary": run.summary,
            }

        run.stop_requested = True
        await self._driver.stop_task(run.instance_id)

        try:
            await asyncio.wait_for(run.done_event.wait(), timeout=timeout_s)
        except TimeoutError as exc:
            raise MaacpError(
                ErrorCode.TIMEOUT,
                f"Timed out waiting for run {run_id} to stop after {timeout_s}s",
                details={"run_id": run_id, "timeout_s": timeout_s},
                hint="任务仍在后台终止中，可再次调用 run_wait 检查状态",
            ) from exc

        return {
            "ok": True,
            "run_id": run.run_id,
            "state": run.state,
            "summary": run.summary,
        }

    async def update_params(self, run_id: str, patch: dict[str, Any]) -> dict[str, Any]:
        """Validate mutability, merge into full params, and call `AsstSetTaskParams`."""
        if not isinstance(patch, dict):
            raise MaacpError(
                ErrorCode.SCHEMA_INVALID,
                "patch must be a JSON object",
                details={"run_id": run_id},
            )

        run = self._runs.get(run_id)
        if run is None:
            record = self._store.get_record(run_id)
            raise MaacpError(
                ErrorCode.RUN_NOT_ACTIVE,
                f"Run {run_id} is not active (state={record.state})",
                details={"run_id": run_id, "state": record.state},
            )

        async with run.update_lock:
            if run.is_done or run.state != "running":
                raise MaacpError(
                    ErrorCode.RUN_NOT_ACTIVE,
                    f"Run {run_id} is not active (state={run.state})",
                    details={"run_id": run_id, "state": run.state},
                )

            # 1. Check all patched top-level keys against runtime_mutable_fields
            mutable_set = set(run.spec.runtime_mutable_fields)
            disallowed = sorted(key for key in patch if key not in mutable_set)
            if disallowed:
                raise MaacpError(
                    ErrorCode.PARAM_NOT_MUTABLE,
                    (
                        f"Parameters cannot be modified while {run.task_type} is running: "
                        f"{', '.join(disallowed)}"
                    ),
                    details={
                        "run_id": run_id,
                        "task_type": run.task_type,
                        "fields": disallowed,
                        "runtime_mutable_fields": run.spec.runtime_mutable_fields,
                    },
                    hint="仅 runtime_mutable_fields 中的参数允许运行中修改",
                )

            prev_effective = run.effective_params
            replace_keys = run.spec.replace_on_update_fields

            # 2. Merge patch into current effective_params and prepared core_params
            merged = deep_merge_params(prev_effective, patch, replace_keys=replace_keys)
            ext_keys = set(run.spec.maacp_extensions)
            core_patch = {k: v for k, v in patch.items() if k not in ext_keys}
            merged_core = deep_merge_params(
                run.core_params, core_patch, replace_keys=replace_keys
            )

            # 3. Validate & prepare FULL Core params (preserving prepare()-produced fields!)
            updated = run.spec.prepare_update(
                merged,
                patch,
                run.ctx,
                core_params=merged_core,
            )
            validated = updated.effective_params
            full_core_params = updated.core_params
            new_warnings = list(updated.warnings)

            if run.task_id is None:
                raise MaacpError(
                    ErrorCode.SET_PARAMS_FAILED,
                    f"Run {run_id} does not have an assigned MaaCore task_id",
                    details={"run_id": run_id},
                )

            # 4. Dispatch FULL merged params to worker
            ok = await self._driver.set_task_params(
                run.instance_id,
                task_id=run.task_id,
                params=full_core_params,
            )
            if not ok:
                raise MaacpError(
                    ErrorCode.SET_PARAMS_FAILED,
                    f"AsstSetTaskParams returned false for run {run_id}",
                    details={"run_id": run_id, "task_id": run.task_id},
                )

            changed = sorted(
                k
                for k in patch
                if k not in prev_effective or prev_effective[k] != validated.get(k)
            )

            run.effective_params = validated
            run.core_params = full_core_params
            self._store.update_params(run_id, validated)

            # Notify parser hook if implemented (e.g. SingleStep action counter)
            on_updated = getattr(run.parser, "on_params_updated", None)
            if callable(on_updated):
                on_updated(validated)

            # Append any newly triggered warning codes
            existing_codes = {(w["code"], w["message"]) for w in run.warnings}
            for w in new_warnings:
                sig = (w["code"], w["message"])
                if sig not in existing_codes:
                    run.warnings.append(w)
                    existing_codes.add(sig)

            return {
                "ok": True,
                "run_id": run.run_id,
                "params": copy.deepcopy(validated),
                "changed": changed,
                "warnings": new_warnings,
            }

    def get_run(self, run_id: str) -> dict[str, Any]:
        """Return run metadata and summary for `maa://run/{run_id}`."""
        run = self._runs.get(run_id)
        if run is not None:
            return {
                "ok": True,
                "run_id": run.run_id,
                "instance_id": run.instance_id,
                "type": run.task_type,
                "state": run.state,
                "done": run.is_done,
                "started_at": run.started_at,
                "ended_at": run.ended_at,
                "elapsed_s": round(run.elapsed_s, 3),
                "progress": run.progress_snapshot(),
                "summary": copy.deepcopy(run.summary),
                "warnings": list(run.warnings),
            }

        record = self._store.get_record(run_id)
        summary = self._store.load_summary(run_id)
        elapsed_s = 0.0
        if record.ended_at:
            with contextlib.suppress(ValueError):
                elapsed_s = max(
                    0.0,
                    (
                        parse_iso_utc(record.ended_at) - parse_iso_utc(record.started_at)
                    ).total_seconds(),
                )
        return {
            "ok": True,
            "run_id": record.run_id,
            "instance_id": record.instance_id,
            "type": record.type,
            "state": record.state,
            "done": record.state in TERMINAL_RUN_STATES,
            "started_at": record.started_at,
            "ended_at": record.ended_at,
            "elapsed_s": round(elapsed_s, 3),
            "progress": {},
            "summary": summary,
            "warnings": [],
        }

    def read_events(
        self,
        run_id: str,
        *,
        since: int = 0,
        raw: bool = False,
    ) -> str:
        """Read NDJSON event stream for `maa://run/{run_id}/events{?since,raw}`."""
        return self._store.read_events(run_id, since=since, raw=raw)

    def read_log(self, run_id: str) -> str:
        """Read worker + MaaCore log excerpt for `maa://run/{run_id}/log`."""
        return self._store.read_log(run_id)

    def read_screenshot(self, run_id: str, index: int) -> bytes:
        """Read PNG bytes for `maa://run/{run_id}/screenshot/{n}`."""
        return self._store.read_screenshot(run_id, index)

    # ------------------------------------------------------------------
    # External worker event / crash ingestion hooks (for W2 integration)
    # ------------------------------------------------------------------

    def on_worker_event(
        self,
        instance_id: str,
        msg: int,
        details: dict[str, Any],
        ts_float: float | None = None,
    ) -> None:
        """Ingest a worker callback event routed by `instance_id`."""
        run_id = self._active_by_instance.get(instance_id)
        if run_id is not None:
            effective_ts = ts_float if ts_float is not None else time.time()
            self._schedule_event(run_id, msg, details, effective_ts)

    def on_worker_crash(
        self,
        instance_id: str,
        *,
        exit_code: int | None = None,
        reason: str = "Worker process exited unexpectedly",
    ) -> None:
        """Mark the active run on `instance_id` as `crashed` when its worker dies."""
        run_id = self._active_by_instance.get(instance_id)
        if run_id is not None:
            self._schedule_crash(run_id, exit_code, reason)

    # ------------------------------------------------------------------
    # Internal event processing, screenshot capture, and finalization
    # ------------------------------------------------------------------

    def _schedule_event(
        self,
        run_id: str,
        msg: int,
        details: dict[str, Any],
        ts_float: float,
    ) -> None:
        loop = self._loop
        if loop is None or loop.is_closed():
            return
        try:
            running_loop = asyncio.get_running_loop()
        except RuntimeError:
            running_loop = None

        if running_loop is loop:
            self._handle_event_on_loop(run_id, msg, details, ts_float)
        else:
            loop.call_soon_threadsafe(self._handle_event_on_loop, run_id, msg, details, ts_float)

    def _schedule_crash(
        self,
        run_id: str,
        exit_code: int | None,
        reason: str,
    ) -> None:
        loop = self._loop
        if loop is None or loop.is_closed():
            return
        try:
            running_loop = asyncio.get_running_loop()
        except RuntimeError:
            running_loop = None

        if running_loop is loop:
            self._handle_crash_on_loop(run_id, exit_code, reason)
        else:
            loop.call_soon_threadsafe(self._handle_crash_on_loop, run_id, exit_code, reason)

    def _handle_event_on_loop(
        self,
        run_id: str,
        msg: int,
        details: dict[str, Any],
        ts_float: float,
    ) -> None:
        run = self._runs.get(run_id)
        if run is None or run.is_done or run.finalizing:
            return

        if msg == int(AsstMsg.ReportRequest):
            return

        ts_iso = _format_event_ts(ts_float)

        # 1. Persist raw AsstMsg losslessly
        run.raw_seq += 1
        raw_entry = {"seq": run.raw_seq, "ts": ts_iso, "msg": int(msg), "details": dict(details)}
        run.raw_events.append(raw_entry)
        self._store.append_raw_event(
            run_id,
            raw_seq=run.raw_seq,
            ts=ts_iso,
            msg=int(msg),
            details=details,
        )

        # 2. Task-specific parser pass
        task_events = run.parser.feed(int(msg), details, ts_iso)
        task_handled_extra = bool(getattr(run.parser, "handled_last_extra", False)) or (
            int(msg) == int(AsstMsg.SubTaskExtraInfo) and bool(task_events)
        )

        # 3. Common event mapping & summary.common state accumulation
        prev_err_count = len(run.common_state.errors)
        common_events = map_common_event(
            int(msg),
            details,
            ts_iso,
            common_state=run.common_state,
            key_task_prefixes=run.key_task_prefixes,
            task_handled_extra=task_handled_extra,
        )

        # 4. Push semantic events through duplicate compressor & persist
        for ev in (*common_events, *task_events):
            stored, _is_new = run.compressor.push(ev)
            self._store.append_semantic_event(run_id, stored)

        # 5. Trigger auto failure screenshot on error events (max 5 per run)
        is_error_msg = int(msg) in {
            int(AsstMsg.SubTaskError),
            int(AsstMsg.TaskChainError),
            int(AsstMsg.InternalError),
            int(AsstMsg.InitFailed),
        } or run.common_state.connection_lost_reason is not None

        if is_error_msg and run.screenshot_slots_reserved < MAX_FAILURE_SCREENSHOTS:
            err_ref = (
                run.common_state.errors[-1]
                if len(run.common_state.errors) > prev_err_count
                else None
            )
            self._schedule_failure_screenshot(run, ts_iso=ts_iso, error_entry=err_ref)

        # Wake up any return_on_event waiters
        run.change_event.set()
        run.change_event.clear()

        # 6. Check terminal triggers
        should_finalize = False
        forced_status: str | None = None
        if int(msg) == int(AsstMsg.AllTasksCompleted):
            should_finalize = True
        elif run.common_state.connection_lost_reason is not None or int(msg) in {
            int(AsstMsg.InternalError),
            int(AsstMsg.InitFailed),
        }:
            should_finalize = True
            forced_status = "failed"

        if should_finalize:
            self._start_finalization(run, forced_status=forced_status)

    def _handle_crash_on_loop(
        self,
        run_id: str,
        exit_code: int | None,
        reason: str,
    ) -> None:
        run = self._runs.get(run_id)
        if run is None or run.is_done or run.finalizing:
            return
        ts_iso = format_iso_utc(utc_now(), timespec="milliseconds")
        msg_text = f"Worker 崩溃：{reason}" + (
            f"（exit_code={exit_code}）" if exit_code is not None else ""
        )
        run.common_state.terminal_status = "crashed"
        run.common_state.record_error(
            kind="chain.error",
            subtask=None,
            what="CORE_CRASHED",
            message=msg_text,
            hint="worker 异常退出，实例已断开连接",
        )
        crash_ev = SemanticEvent(
            kind="chain.error",
            text=msg_text,
            data={"error": "CORE_CRASHED", "exit_code": exit_code, "reason": reason},
            ts=ts_iso,
        )
        stored, _ = run.compressor.push(crash_ev)
        self._store.append_semantic_event(run_id, stored)
        run.change_event.set()
        run.change_event.clear()
        self._start_finalization(run, forced_status="crashed")

    def _schedule_failure_screenshot(
        self,
        run: _ActiveRun,
        *,
        ts_iso: str,
        error_entry: dict[str, Any] | None,
    ) -> None:
        if run.screenshot_slots_reserved >= MAX_FAILURE_SCREENSHOTS:
            return
        slot_index = run.screenshot_slots_reserved
        run.screenshot_slots_reserved += 1

        async def _capture() -> None:
            try:
                png_bytes = await self._driver.capture_cached_screenshot(run.instance_id)
                if not png_bytes:
                    return
                _, uri = self._store.save_screenshot(run.run_id, slot_index, png_bytes)
                run.common_state.screenshots.append(uri)
                if error_entry is not None and "failure_screenshot_uri" not in error_entry:
                    error_entry["failure_screenshot_uri"] = uri
                ev = SemanticEvent(
                    kind="screenshot",
                    text=f"错误自动截图 #{slot_index}",
                    data={"uri": uri, "failure_screenshot_uri": uri, "index": slot_index},
                    ts=ts_iso,
                )
                stored, _ = run.compressor.push(ev)
                self._store.append_semantic_event(run.run_id, stored)
                run.change_event.set()
                run.change_event.clear()
            except Exception:
                logger.debug(
                    "Failed to capture automatic failure screenshot for run %s",
                    run.run_id,
                    exc_info=True,
                )

        task = asyncio.create_task(_capture(), name=f"maacp-errshot-{run.run_id}-{slot_index}")
        run.pending_screenshots.append(task)

    def _start_finalization(
        self,
        run: _ActiveRun,
        *,
        forced_status: str | None = None,
    ) -> None:
        if run.finalizing or run.is_done:
            return
        run.finalizing = True
        run.finalize_task = asyncio.create_task(
            self._finalize_run(run, forced_status=forced_status),
            name=f"maacp-finalize-{run.run_id}",
        )

    async def _finalize_run(
        self,
        run: _ActiveRun,
        *,
        forced_status: str | None = None,
    ) -> None:
        try:
            # Wait briefly for any in-flight automatic error screenshots
            if run.pending_screenshots:
                with contextlib.suppress(TimeoutError):
                    await asyncio.wait_for(
                        asyncio.gather(*run.pending_screenshots, return_exceptions=True),
                        timeout=3.0,
                    )

            # Determine canonical terminal status
            if forced_status is not None:
                status = forced_status
            elif run.common_state.terminal_status is not None:
                status = run.common_state.terminal_status
            elif run.stop_requested:
                status = "stopped"
            elif run.common_state.errors:
                status = "failed"
            else:
                status = "succeeded"

            ended_at = format_iso_utc(utc_now(), timespec="milliseconds")
            run.ended_at = ended_at
            run.ended_mono = time.monotonic()

            common = run.common_state.build_common_summary(
                status=status,
                started_at=run.started_at,
                ended_at=ended_at,
                duration_s=run.elapsed_s,
                params=run.effective_params,
            )

            parser_state = run.parser.state()
            if run.missing_key_tasks:
                parser_state["_missing_key_tasks"] = sorted(run.missing_key_tasks)

            latest_refs: dict[str, str] | None = None
            post_run = getattr(run.spec, "post_run", None)
            if callable(post_run):
                try:
                    post_res = post_run(parser_state, common, run.prepared, run.ctx)
                    if inspect.isawaitable(post_res):
                        post_res = await post_res
                    if isinstance(post_res, dict):
                        latest_refs = {str(k): str(v) for k, v in post_res.items()}
                except Exception as exc:
                    logger.exception("post_run failed for run %s", run.run_id)
                    common["errors"].append(
                        {
                            "kind": "post_run.error",
                            "subtask": None,
                            "what": type(exc).__name__,
                            "message": str(exc),
                        }
                    )

            task_summary = run.spec.summarize(parser_state, common)
            full_summary: dict[str, Any] = {
                "common": common,
                run.spec.type: task_summary,
            }

            run.state = status
            run.summary = full_summary
            self._store.finalize_run(
                run_id=run.run_id,
                state=status,
                ended_at=ended_at,
                summary=full_summary,
            )

            self._cleanup_temp_files(run.prepared.temp_files)
            if self._active_by_instance.get(run.instance_id) == run.run_id:
                self._active_by_instance.pop(run.instance_id, None)

            self._driver.mark_run_finished(
                run.instance_id,
                run.run_id,
                state=status,
                latest_refs=latest_refs,
            )

            # Retention cleanup (best-effort)
            with contextlib.suppress(Exception):
                self._store.cleanup(
                    retain_count=self._settings.runs.retain_count,
                    retain_days=self._settings.runs.retain_days,
                )
        finally:
            run.done_event.set()
            run.change_event.set()

    @staticmethod
    def _cleanup_temp_files(temp_files: list[Path]) -> None:
        for path in temp_files:
            with contextlib.suppress(OSError):
                Path(path).unlink(missing_ok=True)

    async def _wait_for_run(
        self,
        run: _ActiveRun,
        *,
        timeout_s: float,
        since_seq: int,
        return_on_event: bool,
        progress_cb: Any,
    ) -> None:
        deadline = time.monotonic() + timeout_s
        next_progress = time.monotonic() + self._progress_interval_s

        while not run.is_done:
            if return_on_event:
                min_seq = max(1, since_seq)
                if any(ev.seq >= min_seq for ev in run.compressor.events):
                    return

            now = time.monotonic()
            remaining = deadline - now
            if remaining <= 0:
                return

            if progress_cb is not None:
                wait_slice = min(remaining, max(0.01, next_progress - now))
            else:
                wait_slice = remaining

            done_task = asyncio.create_task(run.done_event.wait())
            wait_tasks: set[asyncio.Task[Any]] = {done_task}
            change_task: asyncio.Task[Any] | None = None
            if return_on_event:
                change_task = asyncio.create_task(run.change_event.wait())
                wait_tasks.add(change_task)

            try:
                _done, _pending = await asyncio.wait(
                    wait_tasks,
                    timeout=wait_slice,
                    return_when=asyncio.FIRST_COMPLETED,
                )
            finally:
                for t in wait_tasks:
                    if not t.done():
                        t.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await asyncio.gather(*wait_tasks, return_exceptions=True)

            if run.is_done:
                return

            if return_on_event:
                min_seq = max(1, since_seq)
                if any(ev.seq >= min_seq for ev in run.compressor.events):
                    return

            if progress_cb is not None and time.monotonic() >= next_progress:
                await _invoke_progress_cb(
                    progress_cb,
                    len(run.compressor.events),
                    run.last_event_text(),
                )
                next_progress = time.monotonic() + self._progress_interval_s

    def _format_active_response(
        self,
        run: _ActiveRun,
        *,
        since_seq: int,
        max_events: int,
        include_raw: bool,
    ) -> dict[str, Any]:
        events, next_seq, truncated = run.compressor.slice_since(
            since_seq,
            max_events=max_events,
        )
        payload: dict[str, Any] = {
            "ok": True,
            "run_id": run.run_id,
            "instance_id": run.instance_id,
            "type": run.task_type,
            "state": run.state,
            "done": run.is_done,
            "started_at": run.started_at,
            "elapsed_s": round(run.elapsed_s, 3),
            "events": events,
            "next_seq": next_seq,
            "truncated": truncated,
            "progress": run.progress_snapshot(),
            "summary": copy.deepcopy(run.summary) if run.is_done else None,
            "warnings": list(run.warnings),
        }
        if include_raw:
            min_seq = max(1, since_seq)
            raw_slice = [
                {
                    "seq": r["seq"],
                    "ts": r["ts"],
                    "msg": r["msg"],
                    "details": truncate_json_value(r["details"]),
                }
                for r in run.raw_events
                if r["seq"] >= min_seq
            ][:max_events]
            payload["raw_events"] = raw_slice
        return payload

    def _format_persisted_response(
        self,
        run_id: str,
        *,
        since_seq: int,
        max_events: int,
        include_raw: bool,
    ) -> dict[str, Any]:
        record = self._store.get_record(run_id)
        summary = self._store.load_summary(run_id)
        all_events = self._store.load_events(run_id, since=since_seq, raw=False)
        truncated = len(all_events) > max_events
        events = all_events[:max_events]
        if events:
            next_seq = int(events[-1]["seq"]) + 1
        else:
            all_prev = self._store.load_events(run_id, since=0, raw=False)
            last_seq = int(all_prev[-1]["seq"]) if all_prev else 0
            next_seq = max(max(1, since_seq), last_seq + 1)

        elapsed_s = 0.0
        if record.ended_at:
            with contextlib.suppress(ValueError):
                elapsed_s = max(
                    0.0,
                    (
                        parse_iso_utc(record.ended_at) - parse_iso_utc(record.started_at)
                    ).total_seconds(),
                )

        payload: dict[str, Any] = {
            "ok": True,
            "run_id": record.run_id,
            "instance_id": record.instance_id,
            "type": record.type,
            "state": record.state,
            "done": record.state in TERMINAL_RUN_STATES,
            "started_at": record.started_at,
            "elapsed_s": round(elapsed_s, 3),
            "events": events,
            "next_seq": next_seq,
            "truncated": truncated,
            "progress": {},
            "summary": summary,
            "warnings": [],
        }
        if include_raw:
            raw_items = self._store.load_events(run_id, since=since_seq, raw=True)[:max_events]
            payload["raw_events"] = [
                {
                    "seq": r["seq"],
                    "ts": r["ts"],
                    "msg": r["msg"],
                    "details": truncate_json_value(r.get("details", {})),
                }
                for r in raw_items
            ]
        return payload


__all__ = [
    "DEFAULT_PROGRESS_INTERVAL_S",
    "MAX_WAIT_TIMEOUT_S",
    "CoreBackendRunDriver",
    "RunDriverProtocol",
    "RunManager",
    "deep_merge_params",
]
