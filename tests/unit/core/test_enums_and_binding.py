# SPDX-License-Identifier: AGPL-3.0-only
"""Unit tests for `maacp.core.enums` and `maacp.core.binding`."""

from __future__ import annotations

import ctypes
from pathlib import Path
from typing import Any

import pytest

from maacp.core.binding import (
    CORE_SYMBOL_MAP,
    CORE_SYMBOL_SPECS,
    EXCLUDED_WIN32_SYMBOLS,
    AsstApiCallback,
    AsstAsyncCallId,
    AsstBool,
    AsstHandle,
    AsstOptionKey,
    AsstSize,
    AsstTaskId,
    bind_core_library,
)
from maacp.core.enums import (
    AsstMsg,
    InstanceOption,
    StaticOption,
    resolve_instance_option_key,
    resolve_static_option_key,
)
from maacp.errors import ErrorCode, MaacpError


def test_asst_msg_enum_values_complete() -> None:
    expected = {
        "InternalError": 0,
        "InitFailed": 1,
        "ConnectionInfo": 2,
        "AllTasksCompleted": 3,
        "AsyncCallInfo": 4,
        "Destroyed": 5,
        "TaskChainError": 10000,
        "TaskChainStart": 10001,
        "TaskChainCompleted": 10002,
        "TaskChainExtraInfo": 10003,
        "TaskChainStopped": 10004,
        "SubTaskError": 20000,
        "SubTaskStart": 20001,
        "SubTaskCompleted": 20002,
        "SubTaskExtraInfo": 20003,
        "SubTaskStopped": 20004,
        "ReportRequest": 30000,
    }
    assert {m.name: int(m) for m in AsstMsg} == expected


def test_static_and_instance_option_enums_and_resolvers() -> None:
    assert StaticOption.CpuOCR == 1
    assert StaticOption.GpuOCR == 2

    assert InstanceOption.TouchMode == 2
    assert InstanceOption.DeploymentWithPause == 3
    assert InstanceOption.AdbLiteEnabled == 4
    assert InstanceOption.KillAdbOnExit == 5
    assert InstanceOption.ClientType == 6

    assert resolve_static_option_key(StaticOption.CpuOCR) is StaticOption.CpuOCR
    assert resolve_static_option_key(2) is StaticOption.GpuOCR
    assert resolve_static_option_key("1") is StaticOption.CpuOCR
    assert resolve_static_option_key("cpu_ocr") is StaticOption.CpuOCR
    assert resolve_static_option_key("GpuOCR") is StaticOption.GpuOCR
    with pytest.raises(ValueError):
        resolve_static_option_key("UnknownStatic")

    assert resolve_instance_option_key(InstanceOption.TouchMode) is InstanceOption.TouchMode
    assert resolve_instance_option_key(3) is InstanceOption.DeploymentWithPause
    assert resolve_instance_option_key("4") is InstanceOption.AdbLiteEnabled
    assert resolve_instance_option_key("adb_lite") is InstanceOption.AdbLiteEnabled
    assert resolve_instance_option_key("kill_adb_on_exit") is InstanceOption.KillAdbOnExit
    assert resolve_instance_option_key("ClientType") is InstanceOption.ClientType
    with pytest.raises(ValueError):
        resolve_instance_option_key("MinitouchEnabled")


def test_symbol_specs_cover_all_non_win32_functions_and_exclude_win32() -> None:
    required_prompt_symbols = {
        "AsstSetUserDir",
        "AsstLoadResource",
        "AsstSetStaticOption",
        "AsstCreate",
        "AsstCreateEx",
        "AsstDestroy",
        "AsstSetInstanceOption",
        "AsstAppendTask",
        "AsstSetTaskParams",
        "AsstStart",
        "AsstStop",
        "AsstRunning",
        "AsstConnected",
        "AsstBackToHome",
        "AsstAsyncConnect",
        "AsstSetConnectionExtras",
        "AsstAsyncClick",
        "AsstAsyncScreencap",
        "AsstGetImage",
        "AsstGetImageBgr",
        "AsstGetUUID",
        "AsstGetTasksList",
        "AsstGetNullSize",
        "AsstGetVersion",
        "AsstLog",
    }
    spec_names = {s.name for s in CORE_SYMBOL_SPECS}
    assert required_prompt_symbols.issubset(spec_names)
    assert "AsstConnect" in spec_names  # Deprecated optional symbol

    for forbidden in EXCLUDED_WIN32_SYMBOLS:
        assert forbidden not in spec_names
        assert forbidden not in CORE_SYMBOL_MAP

    assert CORE_SYMBOL_MAP["AsstCreateEx"].argtypes == (AsstApiCallback, ctypes.c_void_p)
    assert CORE_SYMBOL_MAP["AsstCreateEx"].restype is AsstHandle
    assert CORE_SYMBOL_MAP["AsstSetInstanceOption"].argtypes == (
        AsstHandle,
        AsstOptionKey,
        ctypes.c_char_p,
    )
    assert CORE_SYMBOL_MAP["AsstSetInstanceOption"].restype is AsstBool
    assert CORE_SYMBOL_MAP["AsstAsyncConnect"].restype is AsstAsyncCallId
    assert CORE_SYMBOL_MAP["AsstAppendTask"].restype is AsstTaskId
    assert CORE_SYMBOL_MAP["AsstGetImage"].restype is AsstSize
    assert CORE_SYMBOL_MAP["AsstGetNullSize"].restype is AsstSize


class _FakeFunc:
    def __init__(self, result: Any = None) -> None:
        self.argtypes: list[Any] | None = None
        self.restype: Any = None
        self._result = result

    def __call__(self, *_args: Any) -> Any:
        return self._result


class _FakeDll:
    def __init__(self, symbols: set[str], version: bytes = b"v6.23.5-mock") -> None:
        for sym in symbols:
            if sym == "AsstGetVersion":
                setattr(self, sym, _FakeFunc(version))
            elif sym == "AsstGetNullSize":
                setattr(self, sym, _FakeFunc((1 << 64) - 1))
            else:
                setattr(self, sym, _FakeFunc(1))


def test_bind_core_library_handles_missing_optional_and_missing_required() -> None:
    required_only = {s.name for s in CORE_SYMBOL_SPECS if s.required}
    dll_req = _FakeDll(required_only)
    lib = bind_core_library(dll_req, Path("/fake/libMaaCore.so"))  # type: ignore[arg-type]
    assert lib.get_version() == "v6.23.5-mock"
    assert lib.get_null_size() == (1 << 64) - 1
    assert set(lib.missing_optional) == {s.name for s in CORE_SYMBOL_SPECS if not s.required}
    assert lib.AsstConnect is None
    assert lib.AsstGetImageBgr is None

    # Remove a required symbol -> CORE_LOAD_FAILED listing missing symbols & Core version
    incomplete = set(required_only) - {"AsstAsyncConnect", "AsstGetImage"}
    dll_bad = _FakeDll(incomplete, version=b"v5.0.0-old")
    with pytest.raises(MaacpError) as exc_info:
        bind_core_library(dll_bad, Path("/fake/libMaaCore.so"))  # type: ignore[arg-type]
    err = exc_info.value
    assert err.code is ErrorCode.CORE_LOAD_FAILED
    assert err.details is not None
    assert set(err.details["missing_symbols"]) == {"AsstAsyncConnect", "AsstGetImage"}
    assert err.details["core_version"] == "v5.0.0-old"
    assert "platform_diagnosis" in err.details
