# SPDX-License-Identifier: AGPL-3.0-only
"""Complete non-Win32 ctypes ABI declarations for MaaCore `AsstCaller.h`.

Strictly aligned with ARCHITECTURE.md §4.3. Win32 window attachment APIs
(`AsstAttachWindow`, `AsstAsyncAttachWindow`) are explicitly NOT bound.
"""

from __future__ import annotations

import ctypes
import logging
import sys
from collections.abc import Callable
from ctypes import POINTER, c_char_p, c_int32, c_uint8, c_uint64, c_void_p
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from maacp.errors import ErrorCode, MaacpError

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# C ABI primitive type aliases (ARCHITECTURE.md §4.3)
# ---------------------------------------------------------------------------

AsstHandle = c_void_p
AsstBool = c_uint8
AsstSize = c_uint64
AsstId = c_int32
AsstMsgId = c_int32
AsstTaskId = c_int32
AsstAsyncCallId = c_int32
AsstOptionKey = c_int32

# On Windows, MaaCore uses ASST_CALL (__stdcall on x86, unified ABI on x64/arm64).
# WINFUNCTYPE matches ASST_CALL on Windows and CFUNCTYPE is used on POSIX.
if sys.platform == "win32":
    _FUNC_FACTORY: Any = getattr(ctypes, "WINFUNCTYPE", ctypes.CFUNCTYPE)
else:
    _FUNC_FACTORY = ctypes.CFUNCTYPE

AsstApiCallback: Any = _FUNC_FACTORY(None, AsstMsgId, c_char_p, c_void_p)

# Explicitly excluded Win32 window-binding symbols (ARCHITECTURE.md §4.3)
EXCLUDED_WIN32_SYMBOLS: frozenset[str] = frozenset(
    {
        "AsstAttachWindow",
        "AsstAsyncAttachWindow",
    }
)


@dataclass(frozen=True, slots=True)
class SymbolSpec:
    """Declarative ctypes ABI signature for a single exported `AsstCaller.h` symbol."""

    name: str
    argtypes: tuple[Any, ...]
    restype: Any
    required: bool = True


# Complete table of all non-Win32 functions in AsstCaller.h (ARCHITECTURE.md §4.3)
CORE_SYMBOL_SPECS: tuple[SymbolSpec, ...] = (
    SymbolSpec("AsstSetUserDir", (c_char_p,), AsstBool, required=True),
    SymbolSpec("AsstLoadResource", (c_char_p,), AsstBool, required=True),
    SymbolSpec("AsstSetStaticOption", (AsstOptionKey, c_char_p), AsstBool, required=True),
    SymbolSpec("AsstCreate", (), AsstHandle, required=False),
    SymbolSpec("AsstCreateEx", (AsstApiCallback, c_void_p), AsstHandle, required=True),
    SymbolSpec("AsstDestroy", (AsstHandle,), None, required=True),
    SymbolSpec(
        "AsstSetInstanceOption", (AsstHandle, AsstOptionKey, c_char_p), AsstBool, required=True
    ),
    SymbolSpec(
        "AsstConnect", (AsstHandle, c_char_p, c_char_p, c_char_p), AsstBool, required=False
    ),
    SymbolSpec("AsstAppendTask", (AsstHandle, c_char_p, c_char_p), AsstTaskId, required=True),
    SymbolSpec(
        "AsstSetTaskParams", (AsstHandle, AsstTaskId, c_char_p), AsstBool, required=True
    ),
    SymbolSpec("AsstStart", (AsstHandle,), AsstBool, required=True),
    SymbolSpec("AsstStop", (AsstHandle,), AsstBool, required=True),
    SymbolSpec("AsstRunning", (AsstHandle,), AsstBool, required=True),
    SymbolSpec("AsstConnected", (AsstHandle,), AsstBool, required=True),
    SymbolSpec("AsstBackToHome", (AsstHandle,), AsstBool, required=True),
    SymbolSpec(
        "AsstAsyncConnect",
        (AsstHandle, c_char_p, c_char_p, c_char_p, AsstBool),
        AsstAsyncCallId,
        required=True,
    ),
    SymbolSpec("AsstSetConnectionExtras", (c_char_p, c_char_p), None, required=False),
    SymbolSpec(
        "AsstAsyncClick",
        (AsstHandle, c_int32, c_int32, AsstBool),
        AsstAsyncCallId,
        required=True,
    ),
    SymbolSpec("AsstAsyncScreencap", (AsstHandle, AsstBool), AsstAsyncCallId, required=True),
    SymbolSpec("AsstGetImage", (AsstHandle, c_void_p, AsstSize), AsstSize, required=True),
    SymbolSpec("AsstGetImageBgr", (AsstHandle, c_void_p, AsstSize), AsstSize, required=False),
    SymbolSpec("AsstGetUUID", (AsstHandle, c_char_p, AsstSize), AsstSize, required=True),
    SymbolSpec(
        "AsstGetTasksList",
        (AsstHandle, POINTER(AsstTaskId), AsstSize),
        AsstSize,
        required=True,
    ),
    SymbolSpec("AsstGetNullSize", (), AsstSize, required=True),
    SymbolSpec("AsstGetVersion", (), c_char_p, required=True),
    SymbolSpec("AsstLog", (c_char_p, c_char_p), None, required=False),
)

CORE_SYMBOL_MAP: dict[str, SymbolSpec] = {spec.name: spec for spec in CORE_SYMBOL_SPECS}


class CoreLibrary:
    """Bound MaaCore dynamic library exposing typed ctypes function handles.

    All required symbols are guaranteed present on a successfully constructed
    instance. Optional symbols (such as deprecated `AsstConnect` or fallback
    `AsstGetImageBgr`) may be `None` if absent from the loaded binary.
    """

    def __init__(
        self,
        dll: ctypes.CDLL,
        lib_path: Path,
        *,
        bound_functions: dict[str, Callable[..., Any]],
        missing_optional: tuple[str, ...] = (),
        dll_dir_handle: Any = None,
    ) -> None:
        self.dll: ctypes.CDLL = dll
        self.lib_path: Path = lib_path
        self.missing_optional: tuple[str, ...] = missing_optional
        self._dll_dir_handle: Any = dll_dir_handle
        self._functions: dict[str, Callable[..., Any]] = dict(bound_functions)

        # Typed function attributes for static checkers and ergonomic access
        self.AsstSetUserDir: Callable[[bytes], int] = self._functions["AsstSetUserDir"]
        self.AsstLoadResource: Callable[[bytes], int] = self._functions["AsstLoadResource"]
        self.AsstSetStaticOption: Callable[[int, bytes], int] = self._functions[
            "AsstSetStaticOption"
        ]
        self.AsstCreate: Callable[[], int | None] | None = self._functions.get("AsstCreate")
        self.AsstCreateEx: Callable[[Any, Any], int | None] = self._functions["AsstCreateEx"]
        self.AsstDestroy: Callable[[Any], None] = self._functions["AsstDestroy"]
        self.AsstSetInstanceOption: Callable[[Any, int, bytes], int] = self._functions[
            "AsstSetInstanceOption"
        ]
        self.AsstConnect: Callable[[Any, bytes, bytes, bytes], int] | None = self._functions.get(
            "AsstConnect"
        )
        self.AsstAppendTask: Callable[[Any, bytes, bytes], int] = self._functions[
            "AsstAppendTask"
        ]
        self.AsstSetTaskParams: Callable[[Any, int, bytes], int] = self._functions[
            "AsstSetTaskParams"
        ]
        self.AsstStart: Callable[[Any], int] = self._functions["AsstStart"]
        self.AsstStop: Callable[[Any], int] = self._functions["AsstStop"]
        self.AsstRunning: Callable[[Any], int] = self._functions["AsstRunning"]
        self.AsstConnected: Callable[[Any], int] = self._functions["AsstConnected"]
        self.AsstBackToHome: Callable[[Any], int] = self._functions["AsstBackToHome"]
        self.AsstAsyncConnect: Callable[[Any, bytes, bytes, bytes, int], int] = self._functions[
            "AsstAsyncConnect"
        ]
        self.AsstSetConnectionExtras: Callable[[bytes, bytes], None] | None = self._functions.get(
            "AsstSetConnectionExtras"
        )
        self.AsstAsyncClick: Callable[[Any, int, int, int], int] = self._functions[
            "AsstAsyncClick"
        ]
        self.AsstAsyncScreencap: Callable[[Any, int], int] = self._functions[
            "AsstAsyncScreencap"
        ]
        self.AsstGetImage: Callable[[Any, Any, int], int] = self._functions["AsstGetImage"]
        self.AsstGetImageBgr: Callable[[Any, Any, int], int] | None = self._functions.get(
            "AsstGetImageBgr"
        )
        self.AsstGetUUID: Callable[[Any, Any, int], int] = self._functions["AsstGetUUID"]
        self.AsstGetTasksList: Callable[[Any, Any, int], int] = self._functions[
            "AsstGetTasksList"
        ]
        self.AsstGetNullSize: Callable[[], int] = self._functions["AsstGetNullSize"]
        self.AsstGetVersion: Callable[[], bytes | None] = self._functions["AsstGetVersion"]
        self.AsstLog: Callable[[bytes, bytes], None] | None = self._functions.get("AsstLog")

    @property
    def bound_symbols(self) -> frozenset[str]:
        """Set of all successfully bound MaaCore symbol names."""
        return frozenset(self._functions.keys())

    def has_symbol(self, name: str) -> bool:
        """Return True if `name` was bound on this `CoreLibrary`."""
        return name in self._functions

    def get_version(self) -> str:
        """Return the decoded UTF-8 Core version string."""
        raw = self.AsstGetVersion()
        if not raw:
            return "unknown"
        return raw.decode("utf-8", errors="replace")

    def get_null_size(self) -> int:
        """Return the failure sentinel value reported by `AsstGetNullSize()`."""
        return int(self.AsstGetNullSize())

    def close(self) -> None:
        """Release auxiliary loader handles (such as Windows `add_dll_directory`)."""
        handle = self._dll_dir_handle
        self._dll_dir_handle = None
        if handle is not None:
            close_fn = getattr(handle, "close", None)
            if callable(close_fn):
                close_fn()


def _probe_version_safe(dll: ctypes.CDLL) -> str | None:
    """Best-effort probe of `AsstGetVersion` for richer error reporting."""
    if not hasattr(dll, "AsstGetVersion"):
        return None
    try:
        fn = dll.AsstGetVersion
        fn.argtypes = []
        fn.restype = c_char_p
        raw = fn()
        if isinstance(raw, bytes):
            return raw.decode("utf-8", errors="replace")
    except Exception:
        return None
    return None


def bind_core_library(
    dll: ctypes.CDLL,
    lib_path: Path,
    *,
    dll_dir_handle: Any = None,
    platform_diagnosis: dict[str, Any] | None = None,
) -> CoreLibrary:
    """Inspect and bind all non-Win32 `AsstCaller.h` symbols onto `dll`.

    Missing optional symbols are logged as warnings; missing required symbols
    raise `MaacpError(ErrorCode.CORE_LOAD_FAILED)` listing missing symbols and
    the detected Core version (if `AsstGetVersion` is available).
    """
    bound: dict[str, Callable[..., Any]] = {}
    missing_required: list[str] = []
    missing_optional: list[str] = []

    for spec in CORE_SYMBOL_SPECS:
        assert spec.name not in EXCLUDED_WIN32_SYMBOLS
        if not hasattr(dll, spec.name):
            if spec.required:
                missing_required.append(spec.name)
            else:
                missing_optional.append(spec.name)
                logger.warning(
                    "Optional MaaCore symbol %s not exported by %s",
                    spec.name,
                    lib_path,
                )
            continue

        fn = getattr(dll, spec.name)
        fn.argtypes = list(spec.argtypes)
        fn.restype = spec.restype
        bound[spec.name] = fn

    if missing_required:
        detected_version = _probe_version_safe(dll)
        diag = dict(platform_diagnosis) if platform_diagnosis is not None else {}
        diag.update(
            {
                "missing_symbols": missing_required,
                "missing_optional_symbols": missing_optional,
                "core_version": detected_version,
            }
        )
        raise MaacpError(
            ErrorCode.CORE_LOAD_FAILED,
            f"MaaCore library {lib_path} is missing required symbols: "
            f"{', '.join(missing_required)}",
            details={
                "lib_path": str(lib_path),
                "core_version": detected_version,
                "missing_symbols": missing_required,
                "platform_diagnosis": diag,
            },
            hint="请确认 MaaCore 版本兼容（建议运行 `maacp update --component core`）",
        )

    return CoreLibrary(
        dll,
        lib_path,
        bound_functions=bound,
        missing_optional=tuple(missing_optional),
        dll_dir_handle=dll_dir_handle,
    )


__all__ = [
    "CORE_SYMBOL_MAP",
    "CORE_SYMBOL_SPECS",
    "EXCLUDED_WIN32_SYMBOLS",
    "AsstApiCallback",
    "AsstAsyncCallId",
    "AsstBool",
    "AsstHandle",
    "AsstId",
    "AsstMsgId",
    "AsstOptionKey",
    "AsstSize",
    "AsstTaskId",
    "CoreLibrary",
    "SymbolSpec",
    "bind_core_library",
]
