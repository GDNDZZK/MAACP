# SPDX-License-Identifier: AGPL-3.0-only
"""Worker IPC protocol frames, op definitions, and codec.

Strictly aligned with ARCHITECTURE.md §4.2.
Each logical message consists of 1 UTF-8 JSON frame plus an optional binary frame
when `"blob": true` is present in the JSON header.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from enum import StrEnum
from typing import Any, Protocol, TypeAlias

from maacp.errors import ErrorCode, MaacpError

IPC_PROTOCOL_VERSION = 1


class WorkerOp(StrEnum):
    """Complete set of daemon <-> worker IPC operations (ARCHITECTURE.md §4.2)."""

    HELLO = "hello"
    INIT = "init"
    CREATE = "create"
    SET_INSTANCE_OPTIONS = "set_instance_options"
    CONNECT = "connect"
    RUN = "run"
    SET_PARAMS = "set_params"
    STOP = "stop"
    STATUS = "status"
    SCREENCAP = "screencap"
    CLICK = "click"
    BACK_TO_HOME = "back_to_home"
    LOG = "log"
    DESTROY = "destroy"
    PING = "ping"


# ---------------------------------------------------------------------------
# Per-op typed request & response payload dataclasses
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class HelloArgs:
    def to_dict(self) -> dict[str, Any]:
        return {}

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> HelloArgs:
        return cls()


@dataclass(frozen=True, slots=True)
class HelloResult:
    core_version: str
    maacp_worker_version: str
    pid: int

    def to_dict(self) -> dict[str, Any]:
        return {
            "core_version": self.core_version,
            "maacp_worker_version": self.maacp_worker_version,
            "pid": self.pid,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> HelloResult:
        return cls(
            core_version=str(data["core_version"]),
            maacp_worker_version=str(data["maacp_worker_version"]),
            pid=int(data["pid"]),
        )


@dataclass(frozen=True, slots=True)
class InitArgs:
    user_dir: str
    resource_dirs: list[str] = field(default_factory=list)
    static_options: dict[str, str] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "user_dir": self.user_dir,
            "resource_dirs": list(self.resource_dirs),
            "static_options": dict(self.static_options),
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> InitArgs:
        return cls(
            user_dir=str(data["user_dir"]),
            resource_dirs=[str(p) for p in data.get("resource_dirs", [])],
            static_options={str(k): str(v) for k, v in data.get("static_options", {}).items()},
        )


@dataclass(frozen=True, slots=True)
class CreateArgs:
    def to_dict(self) -> dict[str, Any]:
        return {}

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> CreateArgs:
        return cls()


@dataclass(frozen=True, slots=True)
class SetInstanceOptionsArgs:
    options: dict[str, str] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {"options": dict(self.options)}

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> SetInstanceOptionsArgs:
        return cls(options={str(k): str(v) for k, v in data.get("options", {}).items()})


@dataclass(frozen=True, slots=True)
class ConnectExtras:
    name: str
    json: dict[str, Any]

    def to_dict(self) -> dict[str, Any]:
        return {"name": self.name, "json": dict(self.json)}

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> ConnectExtras:
        return cls(name=str(data["name"]), json=dict(data["json"]))


@dataclass(frozen=True, slots=True)
class ConnectArgs:
    adb_path: str
    address: str
    config: str = "General"
    extras: ConnectExtras | None = None
    timeout_s: float = 50.0

    def to_dict(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "adb_path": self.adb_path,
            "address": self.address,
            "config": self.config,
            "timeout_s": self.timeout_s,
        }
        if self.extras is not None:
            payload["extras"] = self.extras.to_dict()
        return payload

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> ConnectArgs:
        raw_extras = data.get("extras")
        extras = ConnectExtras.from_dict(raw_extras) if isinstance(raw_extras, dict) else None
        return cls(
            adb_path=str(data["adb_path"]),
            address=str(data["address"]),
            config=str(data.get("config", "General")),
            extras=extras,
            timeout_s=float(data.get("timeout_s", 50.0)),
        )


@dataclass(frozen=True, slots=True)
class Size2D:
    w: int
    h: int

    def to_dict(self) -> dict[str, int]:
        return {"w": self.w, "h": self.h}

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> Size2D:
        return cls(w=int(data["w"]), h=int(data["h"]))


@dataclass(frozen=True, slots=True)
class ConnectResult:
    uuid: str
    resolution: Size2D | None = None
    core_frame: Size2D | None = None
    screencap_method: str | None = None
    screencap_cost_ms: int | None = None
    touch_mode: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "uuid": self.uuid,
            "resolution": self.resolution.to_dict() if self.resolution else None,
            "core_frame": self.core_frame.to_dict() if self.core_frame else None,
            "screencap_method": self.screencap_method,
            "screencap_cost_ms": self.screencap_cost_ms,
            "touch_mode": self.touch_mode,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> ConnectResult:
        raw_res = data.get("resolution")
        raw_frame = data.get("core_frame")
        return cls(
            uuid=str(data.get("uuid", "")),
            resolution=Size2D.from_dict(raw_res) if isinstance(raw_res, dict) else None,
            core_frame=Size2D.from_dict(raw_frame) if isinstance(raw_frame, dict) else None,
            screencap_method=(
                str(data["screencap_method"])
                if data.get("screencap_method") is not None
                else None
            ),
            screencap_cost_ms=(
                int(data["screencap_cost_ms"])
                if data.get("screencap_cost_ms") is not None
                else None
            ),
            touch_mode=(
                str(data["touch_mode"]) if data.get("touch_mode") is not None else None
            ),
        )


@dataclass(frozen=True, slots=True)
class RunArgs:
    type: str
    params: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {"type": self.type, "params": dict(self.params)}

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> RunArgs:
        return cls(type=str(data["type"]), params=dict(data.get("params", {})))


@dataclass(frozen=True, slots=True)
class RunResult:
    task_id: int

    def to_dict(self) -> dict[str, Any]:
        return {"task_id": self.task_id}

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> RunResult:
        return cls(task_id=int(data["task_id"]))


@dataclass(frozen=True, slots=True)
class SetParamsArgs:
    task_id: int
    params: dict[str, Any]

    def to_dict(self) -> dict[str, Any]:
        return {"task_id": self.task_id, "params": dict(self.params)}

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> SetParamsArgs:
        return cls(task_id=int(data["task_id"]), params=dict(data["params"]))


@dataclass(frozen=True, slots=True)
class StopArgs:
    def to_dict(self) -> dict[str, Any]:
        return {}

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> StopArgs:
        return cls()


@dataclass(frozen=True, slots=True)
class StatusArgs:
    def to_dict(self) -> dict[str, Any]:
        return {}

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> StatusArgs:
        return cls()


@dataclass(frozen=True, slots=True)
class StatusResult:
    running: bool
    connected: bool
    uuid: str = ""
    tasks: list[int] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "running": self.running,
            "connected": self.connected,
            "uuid": self.uuid,
            "tasks": list(self.tasks),
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> StatusResult:
        return cls(
            running=bool(data["running"]),
            connected=bool(data["connected"]),
            uuid=str(data.get("uuid", "")),
            tasks=[int(t) for t in data.get("tasks", [])],
        )


@dataclass(frozen=True, slots=True)
class ScreencapArgs:
    fresh: bool = True

    def to_dict(self) -> dict[str, Any]:
        return {"fresh": self.fresh}

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> ScreencapArgs:
        return cls(fresh=bool(data.get("fresh", True)))


@dataclass(frozen=True, slots=True)
class ScreencapResult:
    format: str
    bytes: int
    width: int | None = None
    height: int | None = None

    def to_dict(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "format": self.format,
            "bytes": self.bytes,
        }
        if self.width is not None:
            payload["width"] = self.width
        if self.height is not None:
            payload["height"] = self.height
        return payload

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> ScreencapResult:
        return cls(
            format=str(data.get("format", "png")),
            bytes=int(data["bytes"]),
            width=int(data["width"]) if data.get("width") is not None else None,
            height=int(data["height"]) if data.get("height") is not None else None,
        )


@dataclass(frozen=True, slots=True)
class ClickArgs:
    x: int
    y: int

    def to_dict(self) -> dict[str, Any]:
        return {"x": self.x, "y": self.y}

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> ClickArgs:
        return cls(x=int(data["x"]), y=int(data["y"]))


@dataclass(frozen=True, slots=True)
class BackToHomeArgs:
    def to_dict(self) -> dict[str, Any]:
        return {}

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> BackToHomeArgs:
        return cls()


@dataclass(frozen=True, slots=True)
class LogArgs:
    level: str
    message: str

    def to_dict(self) -> dict[str, Any]:
        return {"level": self.level, "message": self.message}

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> LogArgs:
        return cls(level=str(data["level"]), message=str(data["message"]))


@dataclass(frozen=True, slots=True)
class DestroyArgs:
    def to_dict(self) -> dict[str, Any]:
        return {}

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> DestroyArgs:
        return cls()


@dataclass(frozen=True, slots=True)
class PingArgs:
    def to_dict(self) -> dict[str, Any]:
        return {}

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> PingArgs:
        return cls()


# ---------------------------------------------------------------------------
# Envelope wire frames: req / res / evt
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class RequestFrame:
    """Daemon -> worker IPC request frame."""

    id: int
    op: WorkerOp
    args: dict[str, Any] = field(default_factory=dict)
    blob_data: bytes | None = None

    def to_header(self) -> dict[str, Any]:
        header: dict[str, Any] = {
            "t": "req",
            "id": self.id,
            "op": self.op.value,
            "args": self.args,
        }
        if self.blob_data is not None:
            header["blob"] = True
        return header


@dataclass(frozen=True, slots=True)
class ResponseFrame:
    """Worker -> daemon IPC response frame."""

    id: int
    ok: bool
    result: dict[str, Any] | None = None
    error: dict[str, Any] | None = None
    blob_data: bytes | None = None

    @classmethod
    def success(
        cls,
        req_id: int,
        result: dict[str, Any] | None = None,
        *,
        blob_data: bytes | None = None,
    ) -> ResponseFrame:
        return cls(id=req_id, ok=True, result=result or {}, blob_data=blob_data)

    @classmethod
    def failure(
        cls,
        req_id: int,
        code: ErrorCode | str,
        message: str,
        *,
        details: dict[str, Any] | None = None,
        hint: str | None = None,
    ) -> ResponseFrame:
        err: dict[str, Any] = {
            "code": code.value if isinstance(code, ErrorCode) else str(code),
            "message": message,
        }
        if details is not None:
            err["details"] = details
        if hint is not None:
            err["hint"] = hint
        return cls(id=req_id, ok=False, error=err)

    @classmethod
    def from_error(cls, req_id: int, exc: MaacpError) -> ResponseFrame:
        return cls(id=req_id, ok=False, error=exc.to_dict())

    def to_header(self) -> dict[str, Any]:
        header: dict[str, Any] = {"t": "res", "id": self.id, "ok": self.ok}
        if self.ok:
            header["result"] = self.result if self.result is not None else {}
        else:
            header["error"] = self.error or {
                "code": ErrorCode.INTERNAL.value,
                "message": "Unknown worker error",
            }
        if self.blob_data is not None:
            header["blob"] = True
        return header


@dataclass(frozen=True, slots=True)
class EventFrame:
    """Worker -> daemon asynchronous callback event frame (`AsstMsg`)."""

    seq: int
    ts: float
    msg: int
    details: dict[str, Any] = field(default_factory=dict)

    def to_header(self) -> dict[str, Any]:
        return {
            "t": "evt",
            "seq": self.seq,
            "ts": self.ts,
            "msg": self.msg,
            "details": self.details,
        }


WireFrame: TypeAlias = RequestFrame | ResponseFrame | EventFrame


def encode_frame(frame: WireFrame) -> tuple[bytes, bytes | None]:
    """Encode a wire frame to `(json_bytes, optional_blob_bytes)`."""
    header = frame.to_header()
    json_bytes = json.dumps(header, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    blob_data = frame.blob_data if isinstance(frame, (RequestFrame, ResponseFrame)) else None
    return json_bytes, blob_data


def decode_frame(json_bytes: bytes, blob_data: bytes | None = None) -> WireFrame:
    """Decode a UTF-8 JSON header frame (plus optional binary blob) into a typed frame."""
    try:
        header = json.loads(json_bytes.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ValueError(f"Malformed IPC JSON frame: {exc}") from exc

    if not isinstance(header, dict):
        raise ValueError("IPC frame header must be a JSON object")

    frame_type = header.get("t")
    expects_blob = bool(header.get("blob", False))
    if expects_blob and blob_data is None:
        raise ValueError("IPC frame declared blob=true but no binary payload was supplied")

    if frame_type == "req":
        op = WorkerOp(header["op"])
        args = header.get("args", {})
        if not isinstance(args, dict):
            raise ValueError("RequestFrame.args must be a JSON object")
        return RequestFrame(
            id=int(header["id"]),
            op=op,
            args=args,
            blob_data=blob_data if expects_blob else None,
        )

    if frame_type == "res":
        ok = bool(header["ok"])
        if ok:
            result = header.get("result", {})
            if not isinstance(result, dict):
                raise ValueError("ResponseFrame.result must be a JSON object")
            return ResponseFrame(
                id=int(header["id"]),
                ok=True,
                result=result,
                blob_data=blob_data if expects_blob else None,
            )
        error = header.get("error")
        if not isinstance(error, dict):
            raise ValueError("ResponseFrame.error must be a JSON object when ok=false")
        return ResponseFrame(
            id=int(header["id"]),
            ok=False,
            error=error,
            blob_data=blob_data if expects_blob else None,
        )

    if frame_type == "evt":
        details = header.get("details", {})
        if not isinstance(details, dict):
            raise ValueError("EventFrame.details must be a JSON object")
        return EventFrame(
            seq=int(header["seq"]),
            ts=float(header["ts"]),
            msg=int(header["msg"]),
            details=details,
        )

    raise ValueError(f"Unknown IPC frame type: {frame_type!r}")


class BytesConnection(Protocol):
    """Minimal subset of `multiprocessing.connection.Connection` used by IPC."""

    def send_bytes(self, buf: bytes, offset: int = 0, size: int | None = None) -> None: ...
    def recv_bytes(self, maxlength: int | None = None) -> bytes: ...


def send_frame(conn: BytesConnection, frame: WireFrame) -> None:
    """Write a logical frame (JSON header + optional binary blob) over `conn`."""
    header_bytes, blob_bytes = encode_frame(frame)
    conn.send_bytes(header_bytes)
    if blob_bytes is not None:
        conn.send_bytes(blob_bytes)


def recv_frame(conn: BytesConnection) -> WireFrame:
    """Read a logical frame (JSON header + optional binary blob) from `conn`."""
    header_bytes = conn.recv_bytes()
    try:
        raw_header = json.loads(header_bytes.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ValueError(f"Malformed IPC JSON frame: {exc}") from exc
    blob_bytes: bytes | None = None
    if isinstance(raw_header, dict) and raw_header.get("blob") is True:
        blob_bytes = conn.recv_bytes()
    return decode_frame(header_bytes, blob_bytes)


__all__ = [
    "IPC_PROTOCOL_VERSION",
    "BackToHomeArgs",
    "BytesConnection",
    "ClickArgs",
    "ConnectArgs",
    "ConnectExtras",
    "ConnectResult",
    "CreateArgs",
    "DestroyArgs",
    "EventFrame",
    "HelloArgs",
    "HelloResult",
    "InitArgs",
    "LogArgs",
    "PingArgs",
    "RequestFrame",
    "ResponseFrame",
    "RunArgs",
    "RunResult",
    "ScreencapArgs",
    "ScreencapResult",
    "SetInstanceOptionsArgs",
    "SetParamsArgs",
    "Size2D",
    "StatusArgs",
    "StatusResult",
    "StopArgs",
    "WireFrame",
    "WorkerOp",
    "decode_frame",
    "encode_frame",
    "recv_frame",
    "send_frame",
]
