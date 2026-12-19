# SPDX-License-Identifier: AGPL-3.0-only
"""Error codes, warning codes, CLI exit codes, and MaacpError exception.

Strictly aligned with ARCHITECTURE.md §10.
"""

from __future__ import annotations

from enum import IntEnum, StrEnum
from typing import Any, TypedDict


class ErrorCode(StrEnum):
    """Canonical error codes exposed by MAACP tools, daemon, and CLI."""

    # Instance & run state
    BUSY = "BUSY"
    NOT_CONNECTED = "NOT_CONNECTED"
    INSTANCE_NOT_FOUND = "INSTANCE_NOT_FOUND"
    RUN_NOT_FOUND = "RUN_NOT_FOUND"
    REF_NOT_FOUND = "REF_NOT_FOUND"
    INSTANCE_EXISTS = "INSTANCE_EXISTS"
    RUN_NOT_ACTIVE = "RUN_NOT_ACTIVE"

    # Validation & task params
    SCHEMA_INVALID = "SCHEMA_INVALID"
    PARAM_NOT_MUTABLE = "PARAM_NOT_MUTABLE"
    TASK_APPEND_FAILED = "TASK_APPEND_FAILED"
    SET_PARAMS_FAILED = "SET_PARAMS_FAILED"
    VALIDATION_REJECTED = "VALIDATION_REJECTED"

    # Connection, Core & ADB
    CONNECT_FAILED = "CONNECT_FAILED"
    CORE_NOT_INSTALLED = "CORE_NOT_INSTALLED"
    CORE_LOAD_FAILED = "CORE_LOAD_FAILED"
    CORE_CRASHED = "CORE_CRASHED"
    ADB_NOT_FOUND = "ADB_NOT_FOUND"
    ADB_ERROR = "ADB_ERROR"
    UNSUPPORTED_TEXT = "UNSUPPORTED_TEXT"

    # Upstream & network
    UPSTREAM_NOT_FOUND = "UPSTREAM_NOT_FOUND"
    UPSTREAM_BAD_REQUEST = "UPSTREAM_BAD_REQUEST"
    UPSTREAM_ERROR = "UPSTREAM_ERROR"
    NETWORK_ERROR = "NETWORK_ERROR"

    # Updater & daemon/CLI lifecycle
    UPDATE_BLOCKED = "UPDATE_BLOCKED"
    DATA_DIR_LOCKED = "DATA_DIR_LOCKED"
    PORT_IN_USE = "PORT_IN_USE"
    DAEMON_UNAVAILABLE = "DAEMON_UNAVAILABLE"
    DAEMON_SHUTTING_DOWN = "DAEMON_SHUTTING_DOWN"
    AUTH_FAILED = "AUTH_FAILED"

    # Generic
    TIMEOUT = "TIMEOUT"
    INTERNAL = "INTERNAL"


class WarningCode(StrEnum):
    """Non-blocking warning codes attached to successful responses in `warnings[]`."""

    STONE_USE_REQUESTED = "STONE_USE_REQUESTED"
    GACHA_REQUESTED = "GACHA_REQUESTED"
    UNKNOWN_PARAM = "UNKNOWN_PARAM"
    REPORT_NOT_SUPPORTED = "REPORT_NOT_SUPPORTED"
    CORE_STALE = "CORE_STALE"
    MODULE_UNVERIFIED = "MODULE_UNVERIFIED"
    FILTER_UNSUPPORTED = "FILTER_UNSUPPORTED"
    CORE_INCOMPATIBLE = "CORE_INCOMPATIBLE"
    KEY_TASK_MISSING = "KEY_TASK_MISSING"
    FIELD_DROPPED = "FIELD_DROPPED"
    UNDECLARED_OPERATOR = "UNDECLARED_OPERATOR"
    UNKNOWN_OPERATOR = "UNKNOWN_OPERATOR"
    DRONE_TARGET_EMPTY = "DRONE_TARGET_EMPTY"


class CliExitCode(IntEnum):
    """Standard CLI exit codes per ARCHITECTURE.md §10."""

    OK = 0
    ERROR = 1
    USAGE = 2
    DAEMON_NOT_RUNNING = 3
    DATA_DIR_LOCKED = 4
    STOP_TIMEOUT = 5
    CORE_NOT_INSTALLED = 6
    NETWORK_OR_UPSTREAM = 7


class WarningDict(TypedDict):
    """Wire representation of a single non-blocking warning entry."""

    code: str
    message: str


def make_warning(code: WarningCode | str, message: str) -> WarningDict:
    """Construct a wire-format warning dict `{code, message}`."""
    code_str = code.value if isinstance(code, WarningCode) else str(code)
    return {"code": code_str, "message": message}


class MaacpError(Exception):
    """Structured domain exception mapped to MCP error envelopes and CLI exit codes."""

    def __init__(
        self,
        code: ErrorCode | str,
        message: str,
        details: dict[str, Any] | None = None,
        hint: str | None = None,
    ) -> None:
        self.code: ErrorCode = code if isinstance(code, ErrorCode) else ErrorCode(code)
        self.message: str = message
        self.details: dict[str, Any] | None = details
        self.hint: str | None = hint
        super().__init__(f"[{self.code.value}] {message}")

    def to_dict(self) -> dict[str, Any]:
        """Serialize the inner `error` payload object."""
        payload: dict[str, Any] = {
            "code": self.code.value,
            "message": self.message,
        }
        if self.details is not None:
            payload["details"] = self.details
        if self.hint is not None:
            payload["hint"] = self.hint
        return payload

    def to_envelope(self) -> dict[str, Any]:
        """Serialize to the canonical `{ok: false, error: {...}}` envelope."""
        return {"ok": False, "error": self.to_dict()}


__all__ = [
    "CliExitCode",
    "ErrorCode",
    "MaacpError",
    "WarningCode",
    "WarningDict",
    "make_warning",
]
