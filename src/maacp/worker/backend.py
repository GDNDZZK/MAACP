# SPDX-License-Identifier: AGPL-3.0-only
"""CoreBackend Protocol defining the worker-side MaaCore execution interface.

Concrete implementations (`CtypesBackend`, `FakeBackend`) are provided by W1.
"""

from __future__ import annotations

import ctypes
import json
import logging
import os
import queue
import threading
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Protocol, runtime_checkable

from maacp._version import __version__
from maacp.core.binding import AsstApiCallback, AsstTaskId, CoreLibrary
from maacp.core.enums import (
    AsstMsg,
    InstanceOption,
    resolve_instance_option_key,
    resolve_static_option_key,
)
from maacp.core.loader import load_core
from maacp.errors import ErrorCode, MaacpError
from maacp.worker.fake_scenarios import (
    MINIMAL_PNG_BYTES,
    EventRecorder,
    JsonlFakeScenarioLoader,
    ScenarioDirectives,
    extract_directives,
    make_minimal_png,
    parse_png_dimensions,
)
from maacp.worker.protocol import (
    ClickArgs,
    ConnectArgs,
    ConnectResult,
    HelloResult,
    InitArgs,
    LogArgs,
    RunArgs,
    RunResult,
    ScreencapArgs,
    ScreencapResult,
    SetInstanceOptionsArgs,
    SetParamsArgs,
    Size2D,
    StatusResult,
)

# Callback signature invoked by a backend when MaaCore emits an AsstMsg event:
# (msg_id, details_dict, unix_timestamp_float) -> None
EventCallback = Callable[[int, dict[str, Any], float], None]


@runtime_checkable
class CoreBackend(Protocol):
    """Abstract interface implemented by both `CtypesBackend` and `FakeBackend`.

    Covers all 14 Core-facing operations specified in ARCHITECTURE.md §4.2
    and IMPLEMENTATION_PLAN.md §2 (W0).
    """

    def set_event_callback(self, callback: EventCallback) -> None:
        """Register the callback that receives asynchronous `AsstMsg` events."""
        ...

    def hello(self) -> HelloResult:
        """Return Core version, worker version, and worker PID."""
        ...

    def init(self, args: InitArgs) -> dict[str, Any]:
        """Configure user dir, static options (OCR), and load layered resources."""
        ...

    def create(self) -> dict[str, Any]:
        """Create the underlying MaaCore handle via `AsstCreateEx`."""
        ...

    def set_instance_options(self, args: SetInstanceOptionsArgs) -> dict[str, Any]:
        """Apply instance options via `AsstSetInstanceOption`."""
        ...

    def connect(self, args: ConnectArgs) -> ConnectResult:
        """Connect to the target ADB device/emulator and return device metadata."""
        ...

    def run(self, args: RunArgs) -> RunResult:
        """Append a single task (`AsstAppendTask`) and start (`AsstStart`)."""
        ...

    def set_params(self, args: SetParamsArgs) -> dict[str, Any]:
        """Update running task parameters with full merged params (`AsstSetTaskParams`)."""
        ...

    def stop(self) -> dict[str, Any]:
        """Request current task chain stop (`AsstStop`)."""
        ...

    def status(self) -> StatusResult:
        """Query running/connected flags, device UUID, and active task IDs."""
        ...

    def screencap(self, args: ScreencapArgs) -> tuple[ScreencapResult, bytes]:
        """Capture or fetch cached PNG screenshot bytes (`AsstAsyncScreencap`/`AsstGetImage`)."""
        ...

    def click(self, args: ClickArgs) -> dict[str, Any]:
        """Click at Core-space coordinates `(x, y)` via `AsstAsyncClick`."""
        ...

    def back_to_home(self) -> dict[str, Any]:
        """Return game to home screen via `AsstBackToHome`."""
        ...

    def log(self, args: LogArgs) -> dict[str, Any]:
        """Write an entry into MaaCore's `asst.log` via `AsstLog`."""
        ...

    def destroy(self) -> dict[str, Any]:
        """Stop tasks and destroy MaaCore handle (`AsstStop` + `AsstDestroy`)."""
        ...


@dataclass(frozen=True, slots=True)
class FakeScenarioEvent:
    """Single scripted line in a `tests/fixtures/core_events/**/*.jsonl` scenario."""

    msg: int
    details: dict[str, Any] = field(default_factory=dict)
    delay_ms: int = 0
    directive: str | None = None  # e.g. crash_after, hang_after, connect_fail, append_fail
    directive_arg: Any = None


@runtime_checkable
class FakeScenarioLoader(Protocol):
    """Protocol for loading scripted `FakeBackend` JSONL scenarios (W1 / tests)."""

    def load(self, scenario: str | Path) -> list[FakeScenarioEvent]:
        """Resolve a scenario name or JSONL path into ordered scenario events."""
        ...


# ---------------------------------------------------------------------------
# Concrete implementations (W1): CtypesBackend & FakeBackend
# ---------------------------------------------------------------------------

logger = logging.getLogger(__name__)

DEFAULT_IMAGE_BUFFER_SIZE: int = 16 * 1024 * 1024  # 16 MiB (ARCHITECTURE.md §4.3)
_UUID_BUFFER_SIZE: int = 256
_TASKS_BUFFER_CAPACITY: int = 256

# Module-level strong reference table preventing Python GC from collecting
# active ctypes callbacks while MaaCore holds their C function pointers.
_ACTIVE_CALLBACKS_LOCK = threading.Lock()
_ACTIVE_CALLBACKS: dict[int, Any] = {}


@dataclass(slots=True)
class _PendingConnect:
    done: threading.Event = field(default_factory=threading.Event)
    call_id: int | None = None
    async_status: bool | None = None
    async_details: dict[str, Any] = field(default_factory=dict)
    connect_failed_reason: str | None = None
    connect_failed_details: dict[str, Any] = field(default_factory=dict)
    resolution: Size2D | None = None
    core_frame: Size2D | None = None
    screencap_method: str | None = None
    screencap_cost_ms: int | None = None
    uuid_from_event: str | None = None


def _extract_size(payload: dict[str, Any]) -> Size2D | None:
    w = payload.get("width", payload.get("w"))
    h = payload.get("height", payload.get("h"))
    if isinstance(w, (int, float)) and isinstance(h, (int, float)) and w > 0 and h > 0:
        return Size2D(w=int(w), h=int(h))
    return None


def _decode_callback_details(raw_bytes: bytes) -> dict[str, Any]:
    if not raw_bytes:
        return {}
    text = raw_bytes.decode("utf-8", errors="replace").strip()
    if not text:
        return {}
    try:
        parsed = json.loads(text)
    except json.JSONDecodeError:
        return {"raw": text}
    return parsed if isinstance(parsed, dict) else {"value": parsed}


class CtypesBackend:
    """Real `CoreBackend` implementation backed by `libMaaCore` via ctypes.

    Callback thread safety (ARCHITECTURE.md §4.2):
    - The C callback invoked on MaaCore's internal thread ONLY copies the UTF-8
      `details_json` buffer immediately using `ctypes.string_at(...)` and pushes
      `(msg_id, raw_bytes, timestamp)` onto a lock-free `queue.Queue`.
    - A dedicated dispatcher thread drains the queue, parses JSON, updates
      internal connect waiters, optionally records raw events (`MAACP_RECORD_EVENTS=1`),
      drops `ReportRequest(30000)`, and invokes the registered `EventCallback`.
    - Active callback objects are anchored in module-level `_ACTIVE_CALLBACKS`
      until `destroy()` completes so Python GC cannot invalidate the C pointer.
    """

    def __init__(
        self,
        core_lib_or_dir: CoreLibrary | str | Path,
        *,
        event_recorder: EventRecorder | None = None,
        image_buffer_size: int = DEFAULT_IMAGE_BUFFER_SIZE,
    ) -> None:
        if isinstance(core_lib_or_dir, CoreLibrary):
            self._lib = core_lib_or_dir
            self._owns_lib = False
        else:
            self._lib = load_core(core_lib_or_dir)
            self._owns_lib = True

        self._image_buffer_size = max(1, int(image_buffer_size))
        self._image_buf = ctypes.create_string_buffer(self._image_buffer_size)
        self._event_recorder = event_recorder

        self._handle: Any = None
        self._c_callback: Any = None
        self._callback_key: int | None = None
        self._event_callback: EventCallback | None = None

        self._event_queue: queue.Queue[tuple[int, bytes, float] | None] = queue.Queue()
        self._dispatch_thread: threading.Thread | None = None

        self._state_lock = threading.Lock()
        self._pending_connect: _PendingConnect | None = None
        self._touch_mode: str | None = None
        self._last_resolution: Size2D | None = None
        self._destroyed = False

    @property
    def core_library(self) -> CoreLibrary:
        """Return the underlying bound `CoreLibrary`."""
        return self._lib

    @property
    def handle(self) -> Any:
        """Return the active native `AsstHandle` (or `None` if not created/destroyed)."""
        return self._handle

    def set_event_callback(self, callback: EventCallback) -> None:
        self._event_callback = callback

    def _require_handle(self) -> Any:
        if not self._handle:
            raise MaacpError(
                ErrorCode.INTERNAL,
                "MaaCore handle has not been created yet (call create() first)",
            )
        return self._handle

    # -- Native callback & dispatcher thread --------------------------------

    def _on_native_callback(
        self,
        msg_id: int,
        details_json: bytes | int | None,
        _custom_arg: int | None,
    ) -> None:
        # Execute strictly minimal work on MaaCore's internal C++ thread:
        # copy UTF-8 bytes immediately and enqueue for the dispatcher thread.
        raw_bytes = ctypes.string_at(details_json) if details_json else b""
        self._event_queue.put_nowait((int(msg_id), raw_bytes, time.time()))

    def _start_dispatcher(self) -> None:
        if self._dispatch_thread is not None and self._dispatch_thread.is_alive():
            return
        self._dispatch_thread = threading.Thread(
            target=self._dispatch_loop,
            name="maacp-core-event-dispatcher",
            daemon=True,
        )
        self._dispatch_thread.start()

    def _dispatch_loop(self) -> None:
        while True:
            item = self._event_queue.get()
            if item is None:
                return
            msg_id, raw_bytes, ts = item
            details = _decode_callback_details(raw_bytes)

            if self._event_recorder is not None:
                try:
                    self._event_recorder.record(msg_id, details, ts)
                except Exception:
                    logger.exception("Failed to record AsstMsg %s", msg_id)

            # Discard ReportRequest(30000) per ARCHITECTURE.md §4.2
            if msg_id == int(AsstMsg.ReportRequest):
                continue

            self._inspect_event_for_waiters(msg_id, details)

            cb = self._event_callback
            if cb is not None:
                try:
                    cb(msg_id, details, ts)
                except Exception:
                    logger.exception("Error in worker event callback for msg=%s", msg_id)

    def _inspect_event_for_waiters(self, msg_id: int, details: dict[str, Any]) -> None:
        with self._state_lock:
            pending = self._pending_connect
            if pending is None:
                return

            if msg_id == int(AsstMsg.ConnectionInfo):
                what = str(details.get("what", ""))
                inner = details.get("details")
                inner_dict = inner if isinstance(inner, dict) else details

                if what == "ResolutionGot":
                    size = _extract_size(inner_dict) or _extract_size(details)
                    if size is not None:
                        pending.resolution = size
                        self._last_resolution = size
                elif what in {"ScreencapInfo", "FastestScreencap", "ScreencapMethod"}:
                    method = inner_dict.get("method") or details.get("method")
                    if method is not None:
                        pending.screencap_method = str(method)
                    cost = inner_dict.get("cost_ms", inner_dict.get("cost"))
                    if isinstance(cost, (int, float)):
                        pending.screencap_cost_ms = int(cost)
                elif what == "UUIDGot":
                    uuid_val = inner_dict.get("uuid") or details.get("uuid")
                    if uuid_val:
                        pending.uuid_from_event = str(uuid_val)
                elif what in {
                    "ConnectFailed",
                    "UnsupportedResolution",
                    "AdbVersionNotSupported",
                }:
                    pending.connect_failed_reason = what
                    pending.connect_failed_details = dict(details)

            elif msg_id == int(AsstMsg.AsyncCallInfo):
                what = str(details.get("what", ""))
                ev_call_id = details.get("async_call_id")
                matches_id = (
                    pending.call_id is not None
                    and isinstance(ev_call_id, int)
                    and ev_call_id == pending.call_id
                )
                if what == "Connect" or matches_id:
                    status_val = details.get("status", True)
                    pending.async_status = bool(status_val)
                    pending.async_details = dict(details)
                    pending.done.set()

    # -- CoreBackend operations ---------------------------------------------

    def hello(self) -> HelloResult:
        return HelloResult(
            core_version=self._lib.get_version(),
            maacp_worker_version=__version__,
            pid=os.getpid(),
        )

    def init(self, args: InitArgs) -> dict[str, Any]:
        user_dir_path = Path(args.user_dir)
        user_dir_path.mkdir(parents=True, exist_ok=True)
        if not self._lib.AsstSetUserDir(str(user_dir_path).encode("utf-8")):
            raise MaacpError(
                ErrorCode.CORE_LOAD_FAILED,
                f"AsstSetUserDir failed for {user_dir_path}",
                details={"user_dir": str(user_dir_path)},
            )

        # Static options (CpuOCR / GpuOCR) must be configured before AsstLoadResource
        applied_static: dict[str, str] = {}
        for raw_key, raw_val in args.static_options.items():
            opt_key = resolve_static_option_key(raw_key)
            val_str = str(raw_val)
            if not self._lib.AsstSetStaticOption(int(opt_key), val_str.encode("utf-8")):
                raise MaacpError(
                    ErrorCode.CORE_LOAD_FAILED,
                    f"AsstSetStaticOption failed for {opt_key.name}={val_str!r}",
                    details={"option": opt_key.name, "value": val_str},
                )
            applied_static[opt_key.name] = val_str

        loaded_resources: list[str] = []
        for res_dir in args.resource_dirs:
            if not self._lib.AsstLoadResource(str(res_dir).encode("utf-8")):
                raise MaacpError(
                    ErrorCode.CORE_LOAD_FAILED,
                    f"AsstLoadResource failed for {res_dir}",
                    details={"resource_dir": str(res_dir)},
                )
            loaded_resources.append(str(res_dir))

        return {
            "user_dir": str(user_dir_path),
            "static_options": applied_static,
            "resource_dirs": loaded_resources,
        }

    def create(self) -> dict[str, Any]:
        if self._handle:
            return {"created": True}

        self._destroyed = False
        self._start_dispatcher()

        c_cb = AsstApiCallback(self._on_native_callback)
        cb_key = id(self)
        with _ACTIVE_CALLBACKS_LOCK:
            _ACTIVE_CALLBACKS[cb_key] = c_cb
        self._c_callback = c_cb
        self._callback_key = cb_key

        handle = self._lib.AsstCreateEx(c_cb, None)
        if not handle:
            with _ACTIVE_CALLBACKS_LOCK:
                _ACTIVE_CALLBACKS.pop(cb_key, None)
            self._c_callback = None
            self._callback_key = None
            raise MaacpError(
                ErrorCode.CORE_LOAD_FAILED,
                "AsstCreateEx returned NULL handle",
            )

        self._handle = handle
        return {"created": True}

    def set_instance_options(self, args: SetInstanceOptionsArgs) -> dict[str, Any]:
        handle = self._require_handle()
        applied: dict[str, str] = {}
        for raw_key, raw_val in args.options.items():
            opt_key = resolve_instance_option_key(raw_key)
            val_str = str(raw_val)
            ok = self._lib.AsstSetInstanceOption(handle, int(opt_key), val_str.encode("utf-8"))
            if not ok:
                raise MaacpError(
                    ErrorCode.INTERNAL,
                    f"AsstSetInstanceOption failed for {opt_key.name}={val_str!r}",
                    details={"option": opt_key.name, "value": val_str},
                )
            applied[opt_key.name] = val_str
            if opt_key is InstanceOption.TouchMode:
                self._touch_mode = val_str
        return {"options": applied}

    def connect(self, args: ConnectArgs) -> ConnectResult:
        handle = self._require_handle()

        if args.extras is not None and self._lib.AsstSetConnectionExtras is not None:
            extras_json = json.dumps(args.extras.json, ensure_ascii=False, separators=(",", ":"))
            self._lib.AsstSetConnectionExtras(
                args.extras.name.encode("utf-8"),
                extras_json.encode("utf-8"),
            )

        pending = _PendingConnect()
        with self._state_lock:
            self._pending_connect = pending

        try:
            call_id = int(
                self._lib.AsstAsyncConnect(
                    handle,
                    args.adb_path.encode("utf-8"),
                    args.address.encode("utf-8"),
                    args.config.encode("utf-8"),
                    0,  # block=0 per ARCHITECTURE.md §4.2
                )
            )
            if call_id == 0:
                raise MaacpError(
                    ErrorCode.CONNECT_FAILED,
                    f"AsstAsyncConnect returned 0 for {args.address}",
                    details={"adb_path": args.adb_path, "address": args.address},
                )
            with self._state_lock:
                pending.call_id = call_id

            if not pending.done.wait(timeout=args.timeout_s):
                raise MaacpError(
                    ErrorCode.TIMEOUT,
                    f"Timed out waiting for MaaCore connect to {args.address} ({args.timeout_s}s)",
                    details={"address": args.address, "timeout_s": args.timeout_s},
                )

            if pending.async_status is False or pending.connect_failed_reason is not None:
                reason = pending.connect_failed_reason or "ConnectFailed"
                raise MaacpError(
                    ErrorCode.CONNECT_FAILED,
                    f"MaaCore failed to connect to {args.address}: {reason}",
                    details={
                        "address": args.address,
                        "reason": reason,
                        "async_details": pending.async_details,
                        "connection_details": pending.connect_failed_details,
                    },
                )
        finally:
            with self._state_lock:
                if self._pending_connect is pending:
                    self._pending_connect = None

        uuid_str = self._read_uuid() or (pending.uuid_from_event or "")
        core_frame = pending.core_frame or self._probe_cached_frame_size()
        return ConnectResult(
            uuid=uuid_str,
            resolution=pending.resolution,
            core_frame=core_frame,
            screencap_method=pending.screencap_method,
            screencap_cost_ms=pending.screencap_cost_ms,
            touch_mode=self._touch_mode,
        )

    def run(self, args: RunArgs) -> RunResult:
        handle = self._require_handle()
        params_json = json.dumps(args.params, ensure_ascii=False, separators=(",", ":"))
        task_id = int(
            self._lib.AsstAppendTask(
                handle,
                args.type.encode("utf-8"),
                params_json.encode("utf-8"),
            )
        )
        if task_id == 0:
            raise MaacpError(
                ErrorCode.TASK_APPEND_FAILED,
                f"AsstAppendTask returned 0 for task type {args.type!r}",
                details={"type": args.type},
            )
        if not self._lib.AsstStart(handle):
            raise MaacpError(
                ErrorCode.INTERNAL,
                f"AsstStart returned 0 after appending task {task_id}",
                details={"task_id": task_id, "type": args.type},
            )
        return RunResult(task_id=task_id)

    def set_params(self, args: SetParamsArgs) -> dict[str, Any]:
        handle = self._require_handle()
        params_json = json.dumps(args.params, ensure_ascii=False, separators=(",", ":"))
        ok = self._lib.AsstSetTaskParams(
            handle,
            int(args.task_id),
            params_json.encode("utf-8"),
        )
        if not ok:
            raise MaacpError(
                ErrorCode.SET_PARAMS_FAILED,
                f"AsstSetTaskParams returned 0 for task_id={args.task_id}",
                details={"task_id": args.task_id},
            )
        return {"task_id": args.task_id, "updated": True}

    def stop(self) -> dict[str, Any]:
        handle = self._require_handle()
        ok = bool(self._lib.AsstStop(handle))
        return {"stopped": ok}

    def status(self) -> StatusResult:
        handle = self._require_handle()
        running = bool(self._lib.AsstRunning(handle))
        connected = bool(self._lib.AsstConnected(handle))
        uuid_str = self._read_uuid()
        tasks = self._read_tasks_list()
        return StatusResult(
            running=running,
            connected=connected,
            uuid=uuid_str,
            tasks=tasks,
        )

    def screencap(self, args: ScreencapArgs) -> tuple[ScreencapResult, bytes]:
        handle = self._require_handle()
        if args.fresh:
            call_id = int(self._lib.AsstAsyncScreencap(handle, 1))
            if call_id == 0:
                raise MaacpError(
                    ErrorCode.INTERNAL,
                    "AsstAsyncScreencap returned 0",
                )

        null_size = self._lib.get_null_size()
        size = int(self._lib.AsstGetImage(handle, self._image_buf, self._image_buffer_size))
        if size != null_size and 0 < size <= self._image_buffer_size:
            png_bytes = bytes(self._image_buf.raw[:size])
            dims = parse_png_dimensions(png_bytes)
            width = dims[0] if dims is not None else None
            height = dims[1] if dims is not None else None
            return (
                ScreencapResult(
                    format="png",
                    bytes=len(png_bytes),
                    width=width,
                    height=height,
                ),
                png_bytes,
            )

        # Fallback to raw BGR when PNG retrieval returns null size (ARCHITECTURE.md §4.3)
        if self._lib.AsstGetImageBgr is not None:
            bgr_size = int(
                self._lib.AsstGetImageBgr(handle, self._image_buf, self._image_buffer_size)
            )
            if bgr_size != null_size and 0 < bgr_size <= self._image_buffer_size:
                bgr_bytes = bytes(self._image_buf.raw[:bgr_size])
                width = self._last_resolution.w if self._last_resolution else None
                height = self._last_resolution.h if self._last_resolution else None
                return (
                    ScreencapResult(
                        format="bgr",
                        bytes=len(bgr_bytes),
                        width=width,
                        height=height,
                    ),
                    bgr_bytes,
                )

        raise MaacpError(
            ErrorCode.INTERNAL,
            "AsstGetImage failed (returned AsstGetNullSize or invalid length)",
            details={"returned_size": size, "null_size": null_size},
        )

    def click(self, args: ClickArgs) -> dict[str, Any]:
        handle = self._require_handle()
        call_id = int(self._lib.AsstAsyncClick(handle, int(args.x), int(args.y), 1))
        if call_id == 0:
            raise MaacpError(
                ErrorCode.INTERNAL,
                f"AsstAsyncClick({args.x}, {args.y}) returned 0",
                details={"x": args.x, "y": args.y},
            )
        return {"x": args.x, "y": args.y, "call_id": call_id}

    def back_to_home(self) -> dict[str, Any]:
        handle = self._require_handle()
        ok = bool(self._lib.AsstBackToHome(handle))
        if not ok:
            raise MaacpError(ErrorCode.INTERNAL, "AsstBackToHome returned 0")
        return {"ok": True}

    def log(self, args: LogArgs) -> dict[str, Any]:
        if self._lib.AsstLog is not None:
            self._lib.AsstLog(args.level.encode("utf-8"), args.message.encode("utf-8"))
            return {"logged": True}
        return {"logged": False}

    def destroy(self) -> dict[str, Any]:
        if self._destroyed and self._handle is None:
            return {"destroyed": True}

        handle = self._handle
        self._handle = None
        self._destroyed = True

        if handle:
            try:
                self._lib.AsstStop(handle)
            except Exception:
                logger.exception("AsstStop raised during destroy")
            try:
                self._lib.AsstDestroy(handle)
            except Exception:
                logger.exception("AsstDestroy raised during destroy")

        thread = self._dispatch_thread
        if thread is not None and thread.is_alive():
            self._event_queue.put_nowait(None)
            thread.join(timeout=3.0)
        self._dispatch_thread = None

        cb_key = self._callback_key
        self._callback_key = None
        self._c_callback = None
        if cb_key is not None:
            with _ACTIVE_CALLBACKS_LOCK:
                _ACTIVE_CALLBACKS.pop(cb_key, None)

        if self._event_recorder is not None:
            self._event_recorder.close()

        if self._owns_lib:
            self._lib.close()

        return {"destroyed": True}

    # -- Internal ctypes read helpers ---------------------------------------

    def _read_uuid(self) -> str:
        if not self._handle:
            return ""
        buf = ctypes.create_string_buffer(_UUID_BUFFER_SIZE)
        null_size = self._lib.get_null_size()
        size = int(self._lib.AsstGetUUID(self._handle, buf, _UUID_BUFFER_SIZE))
        if size == null_size or size == 0 or size > _UUID_BUFFER_SIZE:
            return ""
        return buf.raw[:size].rstrip(b"\x00").decode("utf-8", errors="replace")

    def _read_tasks_list(self) -> list[int]:
        if not self._handle:
            return []
        arr = (AsstTaskId * _TASKS_BUFFER_CAPACITY)()
        null_size = self._lib.get_null_size()
        count = int(self._lib.AsstGetTasksList(self._handle, arr, _TASKS_BUFFER_CAPACITY))
        if count == null_size or count == 0 or count > _TASKS_BUFFER_CAPACITY:
            return []
        return [int(arr[i]) for i in range(count)]

    def _probe_cached_frame_size(self) -> Size2D | None:
        if not self._handle:
            return None
        null_size = self._lib.get_null_size()
        size = int(self._lib.AsstGetImage(self._handle, self._image_buf, self._image_buffer_size))
        if size == null_size or size == 0 or size > self._image_buffer_size:
            return None
        dims = parse_png_dimensions(bytes(self._image_buf.raw[: min(size, 64)]))
        if dims is None:
            return None
        return Size2D(w=dims[0], h=dims[1])


class FakeBackend:
    """Scriptable `CoreBackend` backed by JSONL scenarios for deterministic tests.

    Supports directives:
    - `crash_after`: invoke `crash_fn` (default `os._exit(139)`) after N emitted events
    - `hang_after`: enter hung state after N emitted events (blocks worker ping)
    - `connect_fail`: fail `connect()` with `CONNECT_FAILED`
    - `append_fail`: fail `run()` with `TASK_APPEND_FAILED`
    - `disconnect_after`: emit `ConnectionInfo(Disconnect)` and mark disconnected after N events
    - `slow_ms`: add delay (ms) before emitted events
    - `set_params_fail`: fail `set_params()` with `SET_PARAMS_FAILED`
    - `screencap_fail`: fail `screencap()` with `INTERNAL`
    """

    def __init__(
        self,
        scenario: str | Path | Sequence[FakeScenarioEvent] | None = None,
        *,
        loader: FakeScenarioLoader | None = None,
        crash_fn: Callable[[], None] | None = None,
        event_recorder: EventRecorder | None = None,
        core_version: str = "v6.23.5-fake",
        uuid: str = "fake-device-001",
        resolution: Size2D | None = None,
    ) -> None:
        self._loader: FakeScenarioLoader = loader or JsonlFakeScenarioLoader()
        self._crash_fn: Callable[[], None] = crash_fn or (lambda: os._exit(139))
        self._event_recorder = event_recorder
        self._core_version = core_version
        self._uuid = uuid
        self._resolution = resolution or Size2D(w=1280, h=720)
        self._png_bytes = (
            MINIMAL_PNG_BYTES
            if (self._resolution.w, self._resolution.h) == (1280, 720)
            else make_minimal_png(self._resolution.w, self._resolution.h)
        )

        raw_items: list[FakeScenarioEvent]
        if scenario is None:
            raw_items = []
        elif isinstance(scenario, (str, Path)):
            raw_items = list(self._loader.load(scenario))
        else:
            raw_items = list(scenario)

        self._directives: ScenarioDirectives
        self._scenario_events: list[FakeScenarioEvent]
        self._directives, self._scenario_events = extract_directives(raw_items)

        self._event_callback: EventCallback | None = None
        self._lock = threading.Lock()
        self._created = False
        self._connected = False
        self._running = False
        self._hung = False
        self._destroyed = False
        self._next_task_id = 1
        self._active_tasks: dict[int, dict[str, Any]] = {}
        self._instance_options: dict[str, str] = {}
        self._static_options: dict[str, str] = {}
        self._user_dir: str = ""
        self._resource_dirs: list[str] = []
        self._recorded_clicks: list[tuple[int, int]] = []
        self._recorded_logs: list[tuple[str, str]] = []

        self._stop_event = threading.Event()
        self._unhang_event = threading.Event()
        self._playback_thread: threading.Thread | None = None

    @property
    def is_hung(self) -> bool:
        """Return True if the `hang_after` directive has latched this backend."""
        return self._hung

    @property
    def directives(self) -> ScenarioDirectives:
        return self._directives

    @property
    def recorded_clicks(self) -> list[tuple[int, int]]:
        return list(self._recorded_clicks)

    @property
    def recorded_logs(self) -> list[tuple[str, str]]:
        return list(self._recorded_logs)

    @property
    def active_task_params(self) -> dict[int, dict[str, Any]]:
        with self._lock:
            return {tid: dict(params) for tid, params in self._active_tasks.items()}

    def set_event_callback(self, callback: EventCallback) -> None:
        self._event_callback = callback

    def _emit(self, msg: int, details: dict[str, Any]) -> None:
        ts = time.time()
        if self._event_recorder is not None:
            try:
                self._event_recorder.record(msg, details, ts)
            except Exception:
                logger.exception("Failed to record fake AsstMsg %s", msg)

        if msg == int(AsstMsg.ReportRequest):
            return

        cb = self._event_callback
        if cb is not None:
            cb(msg, details, ts)

    def _trigger_hang(self) -> None:
        self._hung = True
        self._unhang_event.wait()

    def _sleep_interruptible(self, delay_ms: int) -> bool:
        """Sleep `delay_ms`; return True if interrupted by stop/destroy."""
        if delay_ms <= 0:
            return self._stop_event.is_set()
        return self._stop_event.wait(timeout=delay_ms / 1000.0)

    def hello(self) -> HelloResult:
        return HelloResult(
            core_version=self._core_version,
            maacp_worker_version=__version__,
            pid=os.getpid(),
        )

    def init(self, args: InitArgs) -> dict[str, Any]:
        self._user_dir = args.user_dir
        self._resource_dirs = list(args.resource_dirs)
        self._static_options = dict(args.static_options)
        if args.user_dir:
            Path(args.user_dir).mkdir(parents=True, exist_ok=True)
        return {
            "user_dir": self._user_dir,
            "static_options": dict(self._static_options),
            "resource_dirs": list(self._resource_dirs),
        }

    def create(self) -> dict[str, Any]:
        self._created = True
        self._destroyed = False
        return {"created": True}

    def set_instance_options(self, args: SetInstanceOptionsArgs) -> dict[str, Any]:
        for raw_key, raw_val in args.options.items():
            opt_key = resolve_instance_option_key(raw_key)
            self._instance_options[opt_key.name] = str(raw_val)
        return {"options": dict(self._instance_options)}

    def connect(self, args: ConnectArgs) -> ConnectResult:
        if self._directives.slow_ms > 0:
            time.sleep(self._directives.slow_ms / 1000.0)

        if self._directives.connect_fail:
            reason = (
                self._directives.connect_fail
                if isinstance(self._directives.connect_fail, str)
                else "ConnectFailed"
            )
            self._emit(
                int(AsstMsg.ConnectionInfo),
                {"what": "ConnectFailed", "why": reason, "address": args.address},
            )
            self._emit(
                int(AsstMsg.AsyncCallInfo),
                {"what": "Connect", "status": False, "details": {"reason": reason}},
            )
            self._connected = False
            raise MaacpError(
                ErrorCode.CONNECT_FAILED,
                f"FakeBackend simulated connect failure: {reason}",
                details={"address": args.address, "reason": reason},
            )

        self._connected = True
        self._emit(
            int(AsstMsg.ConnectionInfo),
            {
                "what": "ResolutionGot",
                "details": {"width": self._resolution.w, "height": self._resolution.h},
            },
        )
        self._emit(
            int(AsstMsg.ConnectionInfo),
            {"what": "UUIDGot", "details": {"uuid": self._uuid}},
        )
        self._emit(
            int(AsstMsg.AsyncCallInfo),
            {"what": "Connect", "status": True, "async_call_id": 1},
        )
        return ConnectResult(
            uuid=self._uuid,
            resolution=self._resolution,
            core_frame=self._resolution,
            screencap_method="FakeScreencap",
            screencap_cost_ms=5,
            touch_mode=self._instance_options.get("TouchMode", "maatouch"),
        )

    def run(self, args: RunArgs) -> RunResult:
        if self._directives.append_fail:
            reason = (
                self._directives.append_fail
                if isinstance(self._directives.append_fail, str)
                else "AsstAppendTask returned 0"
            )
            raise MaacpError(
                ErrorCode.TASK_APPEND_FAILED,
                f"FakeBackend simulated append failure: {reason}",
                details={"type": args.type},
            )

        # Wait for any previous playback thread to finish
        prev = self._playback_thread
        if prev is not None and prev.is_alive():
            self._stop_event.set()
            prev.join(timeout=2.0)

        with self._lock:
            task_id = self._next_task_id
            self._next_task_id += 1
            self._active_tasks = {task_id: dict(args.params)}
            self._running = True

        self._stop_event.clear()
        thread = threading.Thread(
            target=self._playback_run,
            args=(task_id, args.type),
            name=f"maacp-fake-playback-{task_id}",
            daemon=True,
        )
        self._playback_thread = thread
        thread.start()
        return RunResult(task_id=task_id)

    def _playback_run(self, task_id: int, task_type: str) -> None:
        events = (
            list(self._scenario_events)
            if self._scenario_events
            else [
                FakeScenarioEvent(
                    msg=int(AsstMsg.TaskChainStart),
                    details={"taskid": task_id, "taskchain": task_type},
                ),
                FakeScenarioEvent(
                    msg=int(AsstMsg.SubTaskStart),
                    details={"taskid": task_id, "taskchain": task_type, "subtask": task_type},
                ),
                FakeScenarioEvent(
                    msg=int(AsstMsg.SubTaskCompleted),
                    details={"taskid": task_id, "taskchain": task_type, "subtask": task_type},
                ),
                FakeScenarioEvent(
                    msg=int(AsstMsg.TaskChainCompleted),
                    details={"taskid": task_id, "taskchain": task_type},
                ),
                FakeScenarioEvent(
                    msg=int(AsstMsg.AllTasksCompleted),
                    details={"taskid": task_id, "taskchain": task_type},
                ),
            ]
        )

        emitted = 0
        try:
            # Handle N=0 directives before emitting first event
            if self._directives.crash_after == 0:
                self._crash_fn()
                return
            if self._directives.hang_after == 0:
                self._trigger_hang()
                return
            if self._directives.disconnect_after == 0:
                self._handle_simulated_disconnect()
                return

            for ev in events:
                total_delay = max(0, ev.delay_ms) + self._directives.slow_ms
                if self._sleep_interruptible(total_delay):
                    self._emit(
                        int(AsstMsg.TaskChainStopped),
                        {"taskid": task_id, "taskchain": task_type},
                    )
                    self._emit(
                        int(AsstMsg.AllTasksCompleted),
                        {"taskid": task_id, "taskchain": task_type},
                    )
                    return

                self._emit(ev.msg, dict(ev.details))
                emitted += 1

                if (
                    self._directives.crash_after is not None
                    and emitted >= self._directives.crash_after
                ):
                    self._crash_fn()
                    return
                if (
                    self._directives.hang_after is not None
                    and emitted >= self._directives.hang_after
                ):
                    self._trigger_hang()
                    return
                if (
                    self._directives.disconnect_after is not None
                    and emitted >= self._directives.disconnect_after
                ):
                    self._handle_simulated_disconnect()
                    return
        finally:
            with self._lock:
                self._running = False
                self._active_tasks.pop(task_id, None)

    def _handle_simulated_disconnect(self) -> None:
        with self._lock:
            self._connected = False
            self._running = False
        self._emit(
            int(AsstMsg.ConnectionInfo),
            {"what": "Disconnect", "reason": "simulated_disconnect"},
        )

    def set_params(self, args: SetParamsArgs) -> dict[str, Any]:
        if self._directives.set_params_fail:
            raise MaacpError(
                ErrorCode.SET_PARAMS_FAILED,
                f"FakeBackend simulated set_params failure for task_id={args.task_id}",
                details={"task_id": args.task_id},
            )
        with self._lock:
            if args.task_id not in self._active_tasks:
                raise MaacpError(
                    ErrorCode.SET_PARAMS_FAILED,
                    f"Unknown active task_id={args.task_id}",
                    details={"task_id": args.task_id},
                )
            self._active_tasks[args.task_id] = dict(args.params)
        return {"task_id": args.task_id, "updated": True}

    def stop(self) -> dict[str, Any]:
        self._stop_event.set()
        thread = self._playback_thread
        if thread is not None and thread.is_alive() and not self._hung:
            thread.join(timeout=2.0)
        with self._lock:
            self._running = False
        return {"stopped": True}

    def status(self) -> StatusResult:
        with self._lock:
            return StatusResult(
                running=self._running,
                connected=self._connected,
                uuid=self._uuid if self._connected else "",
                tasks=list(self._active_tasks.keys()),
            )

    def screencap(self, args: ScreencapArgs) -> tuple[ScreencapResult, bytes]:
        if self._directives.screencap_fail:
            raise MaacpError(
                ErrorCode.INTERNAL,
                "FakeBackend simulated screencap failure",
            )
        if args.fresh and self._directives.slow_ms > 0:
            time.sleep(self._directives.slow_ms / 1000.0)
        return (
            ScreencapResult(
                format="png",
                bytes=len(self._png_bytes),
                width=self._resolution.w,
                height=self._resolution.h,
            ),
            self._png_bytes,
        )

    def click(self, args: ClickArgs) -> dict[str, Any]:
        self._recorded_clicks.append((args.x, args.y))
        return {"x": args.x, "y": args.y, "call_id": len(self._recorded_clicks)}

    def back_to_home(self) -> dict[str, Any]:
        return {"ok": True}

    def log(self, args: LogArgs) -> dict[str, Any]:
        self._recorded_logs.append((args.level, args.message))
        return {"logged": True}

    def destroy(self) -> dict[str, Any]:
        self._destroyed = True
        self._stop_event.set()
        self._unhang_event.set()
        thread = self._playback_thread
        if thread is not None and thread.is_alive():
            thread.join(timeout=2.0)
        self._playback_thread = None
        with self._lock:
            self._running = False
            self._connected = False
            self._active_tasks.clear()
        if self._event_recorder is not None:
            self._event_recorder.close()
        return {"destroyed": True}


__all__ = [
    "DEFAULT_IMAGE_BUFFER_SIZE",
    "CoreBackend",
    "CtypesBackend",
    "EventCallback",
    "FakeBackend",
    "FakeScenarioEvent",
    "FakeScenarioLoader",
]

