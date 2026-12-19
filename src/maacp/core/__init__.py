# SPDX-License-Identifier: AGPL-3.0-only
"""MaaCore C API enumerations, ctypes bindings, and cross-platform loader."""

from __future__ import annotations

from maacp.core.binding import (
    CORE_SYMBOL_MAP,
    CORE_SYMBOL_SPECS,
    EXCLUDED_WIN32_SYMBOLS,
    AsstApiCallback,
    AsstAsyncCallId,
    AsstBool,
    AsstHandle,
    AsstId,
    AsstMsgId,
    AsstOptionKey,
    AsstSize,
    AsstTaskId,
    CoreLibrary,
    SymbolSpec,
    bind_core_library,
)
from maacp.core.enums import (
    AsstMsg,
    InstanceOption,
    StaticOption,
    resolve_instance_option_key,
    resolve_static_option_key,
)
from maacp.core.loader import (
    diagnose_linux_failure,
    diagnose_macos_failure,
    diagnose_windows_failure,
    load_core,
    resolve_core_library_path,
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
    "AsstMsg",
    "AsstMsgId",
    "AsstOptionKey",
    "AsstSize",
    "AsstTaskId",
    "CoreLibrary",
    "InstanceOption",
    "StaticOption",
    "SymbolSpec",
    "bind_core_library",
    "diagnose_linux_failure",
    "diagnose_macos_failure",
    "diagnose_windows_failure",
    "load_core",
    "resolve_core_library_path",
    "resolve_instance_option_key",
    "resolve_static_option_key",
]
