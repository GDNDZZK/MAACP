# SPDX-License-Identifier: AGPL-3.0-only
"""MaaCore C API enumeration types (`AsstMsg`, `StaticOption`, `InstanceOption`).

Strictly aligned with `AsstCaller.h` (MaaCore v6.23.5) and ARCHITECTURE.md §4.3.
"""

from __future__ import annotations

from enum import IntEnum


class AsstMsg(IntEnum):
    """Callback message IDs emitted through `AsstApiCallback`."""

    InternalError = 0
    InitFailed = 1
    ConnectionInfo = 2
    AllTasksCompleted = 3
    AsyncCallInfo = 4
    Destroyed = 5

    TaskChainError = 10000
    TaskChainStart = 10001
    TaskChainCompleted = 10002
    TaskChainExtraInfo = 10003
    TaskChainStopped = 10004

    SubTaskError = 20000
    SubTaskStart = 20001
    SubTaskCompleted = 20002
    SubTaskExtraInfo = 20003
    SubTaskStopped = 20004

    ReportRequest = 30000


class StaticOption(IntEnum):
    """Global static option keys accepted by `AsstSetStaticOption`."""

    CpuOCR = 1
    GpuOCR = 2


class InstanceOption(IntEnum):
    """Per-instance option keys accepted by `AsstSetInstanceOption`.

    Note: `MinitouchEnabled = 1` is deprecated and intentionally omitted.
    """

    TouchMode = 2
    DeploymentWithPause = 3
    AdbLiteEnabled = 4
    KillAdbOnExit = 5
    ClientType = 6


_STATIC_OPTION_ALIASES: dict[str, StaticOption] = {
    "cpuocr": StaticOption.CpuOCR,
    "cpu_ocr": StaticOption.CpuOCR,
    "cpu": StaticOption.CpuOCR,
    "gpuocr": StaticOption.GpuOCR,
    "gpu_ocr": StaticOption.GpuOCR,
    "gpu": StaticOption.GpuOCR,
}

_INSTANCE_OPTION_ALIASES: dict[str, InstanceOption] = {
    "touchmode": InstanceOption.TouchMode,
    "touch_mode": InstanceOption.TouchMode,
    "deploymentwithpause": InstanceOption.DeploymentWithPause,
    "deployment_with_pause": InstanceOption.DeploymentWithPause,
    "adbliteenabled": InstanceOption.AdbLiteEnabled,
    "adb_lite_enabled": InstanceOption.AdbLiteEnabled,
    "adb_lite": InstanceOption.AdbLiteEnabled,
    "killadbonexit": InstanceOption.KillAdbOnExit,
    "kill_adb_on_exit": InstanceOption.KillAdbOnExit,
    "clienttype": InstanceOption.ClientType,
    "client_type": InstanceOption.ClientType,
}


def resolve_static_option_key(key: StaticOption | int | str) -> StaticOption:
    """Resolve a `StaticOption` from enum, integer, numeric string, or name alias."""
    if isinstance(key, StaticOption):
        return key
    if isinstance(key, int):
        return StaticOption(key)
    raw = str(key).strip()
    if raw.isdigit():
        return StaticOption(int(raw))
    normalized = raw.lower()
    if normalized in _STATIC_OPTION_ALIASES:
        return _STATIC_OPTION_ALIASES[normalized]
    try:
        return StaticOption[raw]
    except KeyError as exc:
        raise ValueError(f"Unknown StaticOption key: {key!r}") from exc


def resolve_instance_option_key(key: InstanceOption | int | str) -> InstanceOption:
    """Resolve an `InstanceOption` from enum, integer, numeric string, or name alias."""
    if isinstance(key, InstanceOption):
        return key
    if isinstance(key, int):
        return InstanceOption(key)
    raw = str(key).strip()
    if raw.isdigit():
        return InstanceOption(int(raw))
    normalized = raw.lower()
    if normalized in _INSTANCE_OPTION_ALIASES:
        return _INSTANCE_OPTION_ALIASES[normalized]
    try:
        return InstanceOption[raw]
    except KeyError as exc:
        raise ValueError(f"Unknown InstanceOption key: {key!r}") from exc


__all__ = [
    "AsstMsg",
    "InstanceOption",
    "StaticOption",
    "resolve_instance_option_key",
    "resolve_static_option_key",
]
