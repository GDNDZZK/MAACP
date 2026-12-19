# SPDX-License-Identifier: AGPL-3.0-only
"""Worker subprocess entry point and IPC request dispatch loop.

Implements ARCHITECTURE.md §4.1, §4.2, and §2.8.
Invoked by WorkerSupervisor as:
    python -m maacp.worker.main --instance <id>
"""

from __future__ import annotations

import argparse
import contextlib
import logging
import os
import sys
import threading
from collections.abc import Mapping, Sequence
from multiprocessing.connection import Client
from typing import Any

from maacp.errors import ErrorCode, MaacpError
from maacp.logging_setup import log_context, setup_logging
from maacp.worker.backend import CoreBackend, CtypesBackend, FakeBackend
from maacp.worker.fake_scenarios import EventRecorder, create_event_recorder_from_env
from maacp.worker.lifeline import LIFELINE_EXIT_CODE, LifelineGuard, install_lifelines
from maacp.worker.protocol import (
    BytesConnection,
    ClickArgs,
    ConnectArgs,
    EventFrame,
    InitArgs,
    LogArgs,
    RequestFrame,
    ResponseFrame,
    RunArgs,
    ScreencapArgs,
    SetInstanceOptionsArgs,
    SetParamsArgs,
    WorkerOp,
    recv_frame,
    send_frame,
)

logger = logging.getLogger("maacp.worker")

ENV_IPC_ADDRESS = "MAACP_IPC_ADDRESS"
ENV_IPC_AUTHKEY = "MAACP_IPC_AUTHKEY"
ENV_CORE_DIR = "MAACP_CORE_DIR"
ENV_CORE_BACKEND = "MAACP_CORE_BACKEND"
ENV_WORKER_PPID = "MAACP_WORKER_PPID"
ENV_WORKER_LOG_LEVEL = "MAACP_WORKER_LOG_LEVEL"


def parse_authkey(raw: str) -> bytes:
    """Decode hex-encoded IPC `authkey` from `MAACP_IPC_AUTHKEY`."""
    cleaned = raw.strip()
    if not cleaned:
        raise ValueError(f"Missing required environment variable {ENV_IPC_AUTHKEY}")
    try:
        key = bytes.fromhex(cleaned)
    except ValueError as exc:
        raise ValueError(f"{ENV_IPC_AUTHKEY} must be valid hexadecimal bytes") from exc
    if not key:
        raise ValueError(f"{ENV_IPC_AUTHKEY} must not be empty")
    return key


def ipc_family_for_address(address: str) -> str:
    """Return `multiprocessing.connection` family (`AF_PIPE` or `AF_UNIX`) for `address`."""
    if sys.platform == "win32" or address.startswith("\\\\.\\pipe\\"):
        return "AF_PIPE"
    return "AF_UNIX"


def build_backend_from_env(
    instance_id: str,
    env: Mapping[str, str] | None = None,
    *,
    event_recorder: EventRecorder | None = None,
) -> CoreBackend:
    """Instantiate either `FakeBackend` or `CtypesBackend` according to environment."""
    environ = os.environ if env is None else env
    recorder = (
        event_recorder
        if event_recorder is not None
        else create_event_recorder_from_env(instance_id, env=environ)
    )

    backend_spec = environ.get(ENV_CORE_BACKEND, "ctypes").strip()
    if backend_spec == "fake" or backend_spec.startswith("fake:"):
        scenario: str | None = None
        if backend_spec.startswith("fake:"):
            scenario = backend_spec[len("fake:") :]
        return FakeBackend(scenario=scenario, event_recorder=recorder)

    if backend_spec and backend_spec != "ctypes":
        raise MaacpError(
            ErrorCode.CORE_LOAD_FAILED,
            f"Unknown MAACP_CORE_BACKEND value: {backend_spec!r}",
            details={"backend": backend_spec},
        )

    core_dir = environ.get(ENV_CORE_DIR, "").strip()
    if not core_dir:
        raise MaacpError(
            ErrorCode.CORE_NOT_INSTALLED,
            f"{ENV_CORE_DIR} is not set; MaaCore library directory is required",
            hint="运行 `maacp install` 安装 MaaCore 或设置 `MAACP_CORE_DIR`",
        )

    return CtypesBackend(core_dir, event_recorder=recorder)


class WorkerRuntime:
    """Handles IPC framing, thread-safe event forwarding, and all 15 `WorkerOp` dispatches."""

    def __init__(
        self,
        conn: BytesConnection,
        backend: CoreBackend | None,
        *,
        instance_id: str = "default",
        load_error: MaacpError | None = None,
    ) -> None:
        self._conn = conn
        self._backend = backend
        self._instance_id = instance_id
        self._load_error = load_error

        self._send_lock = threading.Lock()
        self._seq_lock = threading.Lock()
        self._seq = 0
        self._shutdown_event = threading.Event()
        self._destroy_requested = False

        if self._backend is not None:
            self._backend.set_event_callback(self._on_backend_event)

    @property
    def destroy_requested(self) -> bool:
        return self._destroy_requested

    def _next_seq(self) -> int:
        with self._seq_lock:
            self._seq += 1
            return self._seq

    def _safe_send(self, frame: ResponseFrame | EventFrame) -> None:
        with self._send_lock:
            if self._shutdown_event.is_set() and isinstance(frame, EventFrame):
                return
            send_frame(self._conn, frame)

    def _on_backend_event(self, msg_id: int, details: dict[str, Any], ts: float) -> None:
        frame = EventFrame(
            seq=self._next_seq(),
            ts=ts,
            msg=msg_id,
            details=details,
        )
        try:
            self._safe_send(frame)
        except (BrokenPipeError, EOFError, OSError):
            logger.debug("IPC connection closed while sending event msg=%s", msg_id)

    def _require_backend(self) -> CoreBackend:
        if self._load_error is not None:
            raise self._load_error
        if self._backend is None:
            raise MaacpError(ErrorCode.CORE_LOAD_FAILED, "Worker backend is not initialized")
        return self._backend

    def handle_request(self, req: RequestFrame) -> ResponseFrame:
        """Dispatch a single `RequestFrame` across all 15 `WorkerOp` operations."""
        op = req.op
        try:
            # If FakeBackend has entered a simulated hang (`hang_after`), block
            # pings and other operations so the supervisor heartbeat timeout triggers.
            if (
                self._backend is not None
                and getattr(self._backend, "is_hung", False)
                and op is not WorkerOp.DESTROY
            ):
                self._shutdown_event.wait()
                return ResponseFrame.failure(
                    req.id,
                    ErrorCode.CORE_CRASHED,
                    "Worker shutdown while hung",
                )
            if op is WorkerOp.PING:
                return ResponseFrame.success(
                    req.id,
                    {"pong": True, "pid": os.getpid(), "instance_id": self._instance_id},
                )

            if op is WorkerOp.DESTROY:
                self._destroy_requested = True
                result: dict[str, Any] = {"destroyed": True}
                if self._backend is not None:
                    result = self._backend.destroy()
                return ResponseFrame.success(req.id, result)

            backend = self._require_backend()

            if op is WorkerOp.HELLO:
                return ResponseFrame.success(req.id, backend.hello().to_dict())

            if op is WorkerOp.INIT:
                args = InitArgs.from_dict(req.args)
                return ResponseFrame.success(req.id, backend.init(args))

            if op is WorkerOp.CREATE:
                return ResponseFrame.success(req.id, backend.create())

            if op is WorkerOp.SET_INSTANCE_OPTIONS:
                args = SetInstanceOptionsArgs.from_dict(req.args)
                return ResponseFrame.success(req.id, backend.set_instance_options(args))

            if op is WorkerOp.CONNECT:
                args = ConnectArgs.from_dict(req.args)
                return ResponseFrame.success(req.id, backend.connect(args).to_dict())

            if op is WorkerOp.RUN:
                args = RunArgs.from_dict(req.args)
                return ResponseFrame.success(req.id, backend.run(args).to_dict())

            if op is WorkerOp.SET_PARAMS:
                args = SetParamsArgs.from_dict(req.args)
                return ResponseFrame.success(req.id, backend.set_params(args))

            if op is WorkerOp.STOP:
                return ResponseFrame.success(req.id, backend.stop())

            if op is WorkerOp.STATUS:
                return ResponseFrame.success(req.id, backend.status().to_dict())

            if op is WorkerOp.SCREENCAP:
                args = ScreencapArgs.from_dict(req.args)
                meta, blob = backend.screencap(args)
                return ResponseFrame.success(req.id, meta.to_dict(), blob_data=blob)

            if op is WorkerOp.CLICK:
                args = ClickArgs.from_dict(req.args)
                return ResponseFrame.success(req.id, backend.click(args))

            if op is WorkerOp.BACK_TO_HOME:
                return ResponseFrame.success(req.id, backend.back_to_home())

            if op is WorkerOp.LOG:
                args = LogArgs.from_dict(req.args)
                return ResponseFrame.success(req.id, backend.log(args))

            return ResponseFrame.failure(
                req.id,
                ErrorCode.SCHEMA_INVALID,
                f"Unsupported WorkerOp: {op!r}",
            )

        except MaacpError as exc:
            return ResponseFrame.from_error(req.id, exc)
        except (KeyError, TypeError, ValueError) as exc:
            return ResponseFrame.failure(
                req.id,
                ErrorCode.SCHEMA_INVALID,
                f"Invalid arguments for op {op.value!r}: {exc}",
            )
        except Exception as exc:
            logger.exception("Unhandled error processing op %s (id=%d)", op.value, req.id)
            return ResponseFrame.failure(
                req.id,
                ErrorCode.INTERNAL,
                f"Worker internal error in {op.value}: {exc}",
            )

    def emergency_stop(self) -> None:
        """Best-effort stop invoked by lifeline when parent process disappears."""
        self._shutdown_event.set()
        if self._backend is not None:
            stopper = threading.Thread(
                target=self._best_effort_stop_backend,
                name="maacp-worker-emergency-stop",
                daemon=True,
            )
            stopper.start()
            stopper.join(timeout=0.5)

    def _best_effort_stop_backend(self) -> None:
        if self._backend is None:
            return
        with contextlib.suppress(Exception):
            self._backend.stop()
    def run_forever(self) -> int:
        """Read and dispatch IPC requests until `destroy` or connection EOF."""
        try:
            while not self._shutdown_event.is_set():
                try:
                    frame = recv_frame(self._conn)
                except (EOFError, BrokenPipeError, OSError):
                    logger.info("Worker IPC connection closed by peer")
                    break
                except ValueError as exc:
                    logger.warning("Ignoring malformed IPC frame: %s", exc)
                    continue

                if not isinstance(frame, RequestFrame):
                    logger.warning("Ignoring non-request frame from daemon: %r", type(frame))
                    continue

                response = self.handle_request(frame)
                try:
                    self._safe_send(response)
                except (EOFError, BrokenPipeError, OSError):
                    logger.info("Worker IPC connection closed while writing response")
                    break

                if self._destroy_requested:
                    self._shutdown_event.set()
                    break
        finally:
            self._shutdown_event.set()
            if self._backend is not None and not self._destroy_requested:
                try:
                    self._backend.destroy()
                except Exception:
                    logger.exception("Error destroying backend on worker exit")
        return 0


def _parse_args(argv: Sequence[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        prog="maacp.worker",
        description="MAACP MaaCore worker subprocess",
    )
    parser.add_argument(
        "--instance",
        required=True,
        help="Instance identifier owned by this worker",
    )
    parser.add_argument(
        "--no-lifeline",
        action="store_true",
        help="Disable stdin/pdeathsig/ppid lifelines (for diagnostics only)",
    )
    return parser.parse_args(argv)


def main(argv: Sequence[str] | None = None) -> int:
    """Entry point for the MAACP worker subprocess."""
    args = _parse_args(argv)
    instance_id: str = str(args.instance)
    log_level = os.environ.get(ENV_WORKER_LOG_LEVEL, "INFO")
    setup_logging(None, level=log_level, logger_name="maacp", also_stderr=True)

    with log_context(instance_id=instance_id):
        address = os.environ.get(ENV_IPC_ADDRESS, "").strip()
        raw_authkey = os.environ.get(ENV_IPC_AUTHKEY, "")
        if not address:
            logger.error("Missing required environment variable %s", ENV_IPC_ADDRESS)
            return 2
        try:
            authkey = parse_authkey(raw_authkey)
        except ValueError as exc:
            logger.error("Invalid IPC authkey: %s", exc)
            return 2

        expected_ppid_raw = os.environ.get(ENV_WORKER_PPID, "").strip()
        expected_ppid = int(expected_ppid_raw) if expected_ppid_raw.isdigit() else None

        runtime_ref: list[WorkerRuntime | None] = [None]

        def _on_parent_dead() -> None:
            rt = runtime_ref[0]
            if rt is not None:
                rt.emergency_stop()
            os._exit(LIFELINE_EXIT_CODE)

        lifeline: LifelineGuard | None = None
        if not args.no_lifeline:
            lifeline = install_lifelines(
                expected_ppid=expected_ppid,
                on_parent_dead=_on_parent_dead,
            )

        family = ipc_family_for_address(address)
        logger.info("Connecting worker to daemon IPC (%s)", family)
        conn = Client(address, family=family, authkey=authkey)

        backend: CoreBackend | None = None
        load_error: MaacpError | None = None
        try:
            backend = build_backend_from_env(instance_id)
        except MaacpError as exc:
            logger.error("Backend initialization failed: %s", exc)
            load_error = exc
        except Exception as exc:
            logger.exception("Unexpected error initializing worker backend")
            load_error = MaacpError(
                ErrorCode.CORE_LOAD_FAILED,
                f"Unexpected error initializing worker backend: {exc}",
            )

        runtime = WorkerRuntime(
            conn,
            backend,
            instance_id=instance_id,
            load_error=load_error,
        )
        runtime_ref[0] = runtime

        try:
            return runtime.run_forever()
        finally:
            if lifeline is not None:
                lifeline.stop()
            with contextlib.suppress(Exception):
                conn.close()

if __name__ == "__main__":
    raise SystemExit(main())


__all__ = [
    "ENV_CORE_BACKEND",
    "ENV_CORE_DIR",
    "ENV_IPC_ADDRESS",
    "ENV_IPC_AUTHKEY",
    "ENV_WORKER_LOG_LEVEL",
    "ENV_WORKER_PPID",
    "WorkerRuntime",
    "build_backend_from_env",
    "ipc_family_for_address",
    "main",
    "parse_authkey",
]
