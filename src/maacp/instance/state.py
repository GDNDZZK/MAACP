# SPDX-License-Identifier: AGPL-3.0-only
"""Instance state machine enums and metadata dataclasses.

Strictly aligned with ARCHITECTURE.md §3 and MCP_SPEC.md §2.2 / §2.4.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from enum import StrEnum
from typing import Any

from maacp.errors import ErrorCode, MaacpError
from maacp.worker.protocol import Size2D

INSTANCE_ID_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,31}$")


class InstanceState(StrEnum):
    """Three-state external instance lifecycle (ARCHITECTURE.md §3)."""

    DISCONNECTED = "Disconnected"
    IDLE = "Idle"
    RUNNING = "Running"


class DisconnectReason(StrEnum):
    """Reason why an instance transitioned to `Disconnected` (MCP_SPEC.md §2.4)."""

    CONNECT_FAILED = "CONNECT_FAILED"
    DEVICE_DISCONNECTED = "DEVICE_DISCONNECTED"
    RESOLUTION_CHANGED = "RESOLUTION_CHANGED"
    CORE_CRASHED = "CORE_CRASHED"
    USER = "USER"


@dataclass(frozen=True, slots=True)
class FrameInfo:
    """Metadata of the latest frame returned by `device_control screenshot`."""

    w: int
    h: int
    ts: str
    core_w: int | None = None
    core_h: int | None = None
    device_w: int | None = None
    device_h: int | None = None
    cached: bool = False
    mime: str = "image/jpeg"

    def to_status_dict(self) -> dict[str, Any]:
        return {"w": self.w, "h": self.h, "ts": self.ts}

    def to_control_dict(self, *, index: int, instance_id: str) -> dict[str, Any]:
        return {
            "index": index,
            "w": self.w,
            "h": self.h,
            "core_w": self.core_w if self.core_w is not None else self.w,
            "core_h": self.core_h if self.core_h is not None else self.h,
            "device_w": self.device_w,
            "device_h": self.device_h,
            "ts": self.ts,
            "cached": self.cached,
            "resource_uri": f"maa://instance/{instance_id}/screenshot",
        }


@dataclass(frozen=True, slots=True)
class ActiveRunInfo:
    """Summary of the currently active run on a `Running` instance."""

    run_id: str
    type: str
    started_at: str
    elapsed_s: float = 0.0

    def to_dict(self) -> dict[str, Any]:
        return {
            "run_id": self.run_id,
            "type": self.type,
            "started_at": self.started_at,
            "elapsed_s": round(self.elapsed_s, 3),
        }


@dataclass(slots=True)
class WorkerInfo:
    """Runtime status of the worker subprocess backing an instance."""

    pid: int | None = None
    stale: bool = False
    restarts: int = 0

    def to_dict(self) -> dict[str, Any]:
        return {
            "pid": self.pid,
            "stale": self.stale,
            "restarts": self.restarts,
        }


@dataclass(slots=True)
class InstanceInfo:
    """Snapshot of a managed MAA instance exposed via `instance_status` / `instance_connect`."""

    instance_id: str
    address: str
    state: InstanceState = InstanceState.DISCONNECTED
    uuid: str | None = None
    adb_path: str | None = None
    config: str = "General"
    touch_mode: str = "maatouch"
    client_type: str = "Official"
    auto_reconnect: bool = True
    resolution: Size2D | None = None
    core_frame: Size2D | None = None
    screencap_method: str | None = None
    screencap_cost_ms: int | None = None
    core_version: str | None = None
    resource_version: dict[str, Any] | None = None
    run: ActiveRunInfo | None = None
    disconnected_reason: DisconnectReason | None = None
    worker: WorkerInfo = field(default_factory=WorkerInfo)
    last_frame: FrameInfo | None = None
    latest_refs: dict[str, str | None] = field(
        default_factory=lambda: {"box_ref": None, "depot_ref": None}
    )

    def to_status_dict(self) -> dict[str, Any]:
        """Serialize to the `instances[]` entry format in MCP_SPEC.md §2.4."""
        return {
            "instance_id": self.instance_id,
            "state": self.state.value,
            "address": self.address,
            "uuid": self.uuid,
            "run": self.run.to_dict() if self.run is not None else None,
            "disconnected_reason": (
                self.disconnected_reason.value if self.disconnected_reason is not None else None
            ),
            "worker": self.worker.to_dict(),
            "last_frame": self.last_frame.to_status_dict() if self.last_frame is not None else None,
            "latest_refs": {
                "box_ref": self.latest_refs.get("box_ref"),
                "depot_ref": self.latest_refs.get("depot_ref"),
            },
        }


def validate_instance_id(instance_id: str) -> str:
    """Validate an explicit `instance_id` against `^[a-z0-9][a-z0-9_-]{0,31}$`."""
    if not INSTANCE_ID_RE.match(instance_id):
        raise MaacpError(
            ErrorCode.SCHEMA_INVALID,
            f"Invalid instance_id: {instance_id!r}",
            details={"instance_id": instance_id, "pattern": INSTANCE_ID_RE.pattern},
            hint="instance_id 须匹配 ^[a-z0-9][a-z0-9_-]{0,31}$",
        )
    return instance_id


def derive_instance_id(address: str) -> str:
    """Derive a default `instance_id` from an ADB address (ARCHITECTURE.md §3).

    Examples:
        - `127.0.0.1:16384` -> `mumu-16384`
        - `emulator-5554` -> `emulator-5554`
        - `192.168.1.5:5555` -> `dev-192-168-1-5-5555`
    """
    raw = address.strip().lower()
    if not raw:
        raise MaacpError(ErrorCode.SCHEMA_INVALID, "ADB address must not be empty")

    # Localhost TCP port heuristic matching emulator defaults
    local_match = re.match(r"^(?:127\.0\.0\.1|localhost):(\d+)$", raw)
    if local_match:
        port = int(local_match.group(1))
        if (16384 <= port <= 16384 + 32 * 15 and (port - 16384) % 32 == 0) or port == 7555:
            return f"mumu-{port}"
        if port == 1717:
            return "playcover-1717"
        return f"local-{port}"

    sanitized = re.sub(r"[^a-z0-9_-]+", "-", raw).strip("-_")
    if not sanitized or not sanitized[0].isalnum():
        sanitized = f"dev-{sanitized}" if sanitized else "dev-0"
    return sanitized[:32]


__all__ = [
    "INSTANCE_ID_RE",
    "ActiveRunInfo",
    "DisconnectReason",
    "FrameInfo",
    "InstanceInfo",
    "InstanceState",
    "WorkerInfo",
    "derive_instance_id",
    "validate_instance_id",
]
