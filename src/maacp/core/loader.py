# SPDX-License-Identifier: AGPL-3.0-only
"""Cross-platform MaaCore shared library loader and failure diagnostics.

Implements ARCHITECTURE.md §4.4 for Linux, Windows, and macOS.
"""

from __future__ import annotations

import contextlib
import ctypes
import logging
import os
import re
import subprocess
import sys
from pathlib import Path
from typing import Any

from maacp.core.binding import CoreLibrary, bind_core_library
from maacp.errors import ErrorCode, MaacpError
from maacp.util.platform import PlatformInfo, get_platform_info
from maacp.util.proc import subprocess_no_window_kwargs

logger = logging.getLogger(__name__)

_LOAD_WITH_ALTERED_SEARCH_PATH = 0x00000008
_GLIBC_PATTERN = re.compile(r"GLIBC_[0-9]+(?:\.[0-9]+)+")
_MACOS_CODESIGN_MARKERS = (
    "code signature invalid",
    "not valid for use in process",
    "code signature in",
    "team id",
    "library validation",
)
_VC_RUNTIME_DLLS = ("MSVCP140.dll", "VCRUNTIME140.dll", "VCRUNTIME140_1.dll")


def resolve_core_library_path(
    lib_dir: str | Path,
    platform_info: PlatformInfo | None = None,
) -> tuple[Path, Path]:
    """Resolve `(resolved_lib_dir, lib_file_path)` from a directory or file path."""
    pinfo = platform_info or get_platform_info()
    target = Path(lib_dir).expanduser().resolve()

    if target.is_file():
        return target.parent, target

    lib_name = pinfo.maacore_lib_name
    direct = target / lib_name
    if direct.is_file():
        return target, direct

    nested = target / "lib" / lib_name
    if nested.is_file():
        return nested.parent, nested

    return target, direct


# ---------------------------------------------------------------------------
# Platform-specific diagnostics
# ---------------------------------------------------------------------------


def _get_linux_glibc_version() -> str | None:
    """Query host glibc version via `os.confstr('CS_GNU_LIBC_VERSION')`."""
    confstr = getattr(os, "confstr", None)
    if not callable(confstr):
        return None
    try:
        val = confstr("CS_GNU_LIBC_VERSION")
        return str(val) if val else None
    except (OSError, ValueError):
        return None


def _run_ldd(lib_path: Path) -> tuple[list[str], str | None]:
    """Run `ldd <lib_path>` when available and extract unresolved `.so` dependencies."""
    try:
        proc = subprocess.run(
            ["ldd", str(lib_path)],
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return [], None

    combined = (proc.stdout or "") + ("\n" + proc.stderr if proc.stderr else "")
    missing: list[str] = []
    for line in combined.splitlines():
        if "not found" in line:
            soname = line.split("=>", 1)[0].strip()
            if soname:
                missing.append(soname)
    return missing, combined.strip() or None


def diagnose_linux_failure(
    lib_path: Path,
    exc: BaseException,
    platform_info: PlatformInfo,
) -> dict[str, Any]:
    """Build Linux-specific failure diagnosis (glibc version & ldd unresolved deps)."""
    err_text = str(exc)
    required_glibc = sorted(set(_GLIBC_PATTERN.findall(err_text)))
    host_glibc = _get_linux_glibc_version()
    missing_deps, ldd_output = _run_ldd(lib_path) if lib_path.is_file() else ([], None)

    advice_parts: list[str] = []
    if required_glibc:
        advice_parts.append(
            f"MaaCore requires {', '.join(required_glibc)} but host provides "
            f"{host_glibc or 'unknown glibc'}; upgrade distro/glibc or use a compatible Core build."
        )
    if missing_deps:
        advice_parts.append(
            f"Missing shared libraries: {', '.join(missing_deps)}. "
            "Ensure LD_LIBRARY_PATH includes the MaaCore lib directory and "
            "system dependencies are installed."
        )
    if not advice_parts:
        advice_parts.append(
            "Verify libMaaCore.so architecture matches host and all sibling .so files are present."
        )

    return {
        "os": platform_info.os_name,
        "arch": platform_info.arch,
        "lib_path": str(lib_path),
        "error": err_text,
        "glibc_version": host_glibc,
        "required_glibc": required_glibc,
        "missing_dependencies": missing_deps,
        "ldd_output": ldd_output,
        "advice": " ".join(advice_parts),
    }


def _check_windows_vc_runtime(arch: str) -> dict[str, Any]:
    """Inspect Windows registry and DLL availability for VC++ 2015-2022 runtime."""
    reg_arch = "ARM64" if arch == "arm64" else "X64"
    reg_path = rf"SOFTWARE\Microsoft\VisualStudio\14.0\VC\Runtimes\{reg_arch}"
    installed: bool | None = None
    reg_version: str | None = None
    missing_dlls: list[str] = []

    if sys.platform == "win32":
        try:
            import winreg

            with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, reg_path) as key:
                val, _ = winreg.QueryValueEx(key, "Installed")
                installed = bool(val)
                try:
                    ver, _ = winreg.QueryValueEx(key, "Version")
                    reg_version = str(ver)
                except OSError:
                    pass
        except OSError:
            installed = False

        win_dll_cls = getattr(ctypes, "WinDLL", None)
        if win_dll_cls is not None:
            for dll_name in _VC_RUNTIME_DLLS:
                try:
                    win_dll_cls(dll_name)
                except OSError:
                    missing_dlls.append(dll_name)

    return {
        "registry_key": f"HKLM\\{reg_path}",
        "vc_runtime_installed": installed,
        "vc_runtime_version": reg_version,
        "missing_vc_dlls": missing_dlls,
    }


def diagnose_windows_failure(
    lib_path: Path,
    exc: BaseException,
    platform_info: PlatformInfo,
) -> dict[str, Any]:
    """Build Windows-specific failure diagnosis (WinError 126 & VC++ runtime check)."""
    err_text = str(exc)
    winerror = getattr(exc, "winerror", None)
    vc_info = _check_windows_vc_runtime(platform_info.arch)
    err_lower = err_text.lower()

    mentions_vc = any(dll.lower() in err_lower for dll in _VC_RUNTIME_DLLS)
    vc_missing = (
        mentions_vc
        or bool(vc_info["missing_vc_dlls"])
        or vc_info["vc_runtime_installed"] is False
    )

    advice_parts: list[str] = []
    if winerror == 126 or vc_missing:
        advice_parts.append(
            f"Missing DLL dependency (WinError {winerror or 'unknown'}). "
            f"Install Microsoft Visual C++ 2015-2022 Redistributable ({platform_info.arch}) "
            "and verify all MaaCore dependency DLLs are alongside MaaCore.dll."
        )
    else:
        advice_parts.append(
            "Verify MaaCore.dll matches host architecture and is not blocked by antivirus software."
        )

    return {
        "os": platform_info.os_name,
        "arch": platform_info.arch,
        "lib_path": str(lib_path),
        "error": err_text,
        "winerror": winerror,
        "missing_vc_runtime": vc_missing,
        **vc_info,
        "advice": " ".join(advice_parts),
    }


def diagnose_macos_failure(
    lib_path: Path,
    exc: BaseException,
    platform_info: PlatformInfo,
    *,
    quarantine_cleared: bool = False,
    codesign_retried: bool = False,
) -> dict[str, Any]:
    """Build macOS-specific failure diagnosis (quarantine / ad-hoc codesign)."""
    err_text = str(exc)
    is_codesign_error = _is_macos_codesign_error(err_text)

    advice_parts: list[str] = []
    if is_codesign_error:
        advice_parts.append(
            "macOS rejected the dylib signature. Run `xattr -dr com.apple.quarantine <lib_dir>` "
            "and `codesign --force --sign - <lib_dir>/*.dylib`, or check `maacp doctor`."
        )
    else:
        advice_parts.append(
            "Verify libMaaCore.dylib and dependent dylibs exist in the lib directory "
            "with DYLD_FALLBACK_LIBRARY_PATH configured."
        )

    return {
        "os": platform_info.os_name,
        "arch": platform_info.arch,
        "lib_path": str(lib_path),
        "error": err_text,
        "quarantine_cleared": quarantine_cleared,
        "codesign_retried": codesign_retried,
        "codesign_error": is_codesign_error,
        "advice": " ".join(advice_parts),
    }


def _is_macos_codesign_error(err_text: str) -> bool:
    lower = err_text.lower()
    return any(marker in lower for marker in _MACOS_CODESIGN_MARKERS)


# ---------------------------------------------------------------------------
# Platform loaders
# ---------------------------------------------------------------------------


def _load_linux(
    lib_dir: Path,
    lib_path: Path,
    platform_info: PlatformInfo,
) -> tuple[ctypes.CDLL, Any]:
    rtld_global = getattr(ctypes, "RTLD_GLOBAL", 0)
    try:
        return ctypes.CDLL(str(lib_path), mode=rtld_global), None
    except OSError as first_exc:
        final_exc: OSError = first_exc
        # Best-effort preload sibling shared libraries in lib_dir (in case rpath/LD_LIBRARY_PATH
        # was not set before worker launch) and retry once.
        sibling_sos = sorted(
            p
            for p in lib_dir.iterdir()
            if p.is_file()
            and p.resolve() != lib_path.resolve()
            and (p.name.endswith(".so") or ".so." in p.name)
        )
        if sibling_sos:
            for dep in sibling_sos:
                with contextlib.suppress(OSError):
                    ctypes.CDLL(str(dep), mode=rtld_global)
            try:
                return ctypes.CDLL(str(lib_path), mode=rtld_global), None
            except OSError as retry_exc:
                final_exc = retry_exc

        diag = diagnose_linux_failure(lib_path, final_exc, platform_info)
        raise MaacpError(
            ErrorCode.CORE_LOAD_FAILED,
            f"Failed to load MaaCore on Linux from {lib_path}: {final_exc}",
            details={
                "lib_dir": str(lib_dir),
                "lib_path": str(lib_path),
                "platform_diagnosis": diag,
            },
            hint=diag["advice"],
        ) from final_exc

def _load_windows(
    lib_dir: Path,
    lib_path: Path,
    platform_info: PlatformInfo,
) -> tuple[ctypes.CDLL, Any]:
    dll_dir_handle: Any = None
    add_dll_dir = getattr(os, "add_dll_directory", None)
    if callable(add_dll_dir):
        try:
            dll_dir_handle = add_dll_dir(str(lib_dir))
        except OSError as exc:
            logger.warning("os.add_dll_directory(%s) failed: %s", lib_dir, exc)

    win_dll_cls: Any = getattr(ctypes, "WinDLL", None)
    if win_dll_cls is None:
        diag = diagnose_windows_failure(
            lib_path,
            RuntimeError("ctypes.WinDLL is unavailable on this runtime"),
            platform_info,
        )
        raise MaacpError(
            ErrorCode.CORE_LOAD_FAILED,
            "ctypes.WinDLL is unavailable on Windows runtime",
            details={
                "lib_dir": str(lib_dir),
                "lib_path": str(lib_path),
                "platform_diagnosis": diag,
            },
            hint=diag["advice"],
        )

    try:
        kernel32 = win_dll_cls("kernel32", use_last_error=True)
        kernel32.SetDllDirectoryW.argtypes = [ctypes.c_wchar_p]
        kernel32.SetDllDirectoryW.restype = ctypes.c_int
        kernel32.SetDllDirectoryW(str(lib_dir))
    except OSError as exc:
        logger.warning("kernel32.SetDllDirectoryW(%s) failed: %s", lib_dir, exc)

    try:
        dll = win_dll_cls(str(lib_path), winmode=_LOAD_WITH_ALTERED_SEARCH_PATH)
        return dll, dll_dir_handle
    except OSError as exc:
        if dll_dir_handle is not None:
            close_fn = getattr(dll_dir_handle, "close", None)
            if callable(close_fn):
                close_fn()
        diag = diagnose_windows_failure(lib_path, exc, platform_info)
        raise MaacpError(
            ErrorCode.CORE_LOAD_FAILED,
            f"Failed to load MaaCore on Windows from {lib_path}: {exc}",
            details={
                "lib_dir": str(lib_dir),
                "lib_path": str(lib_path),
                "platform_diagnosis": diag,
            },
            hint=diag["advice"],
        ) from exc


def _clear_macos_quarantine(lib_dir: Path) -> bool:
    """Remove `com.apple.quarantine` extended attribute recursively (best-effort)."""
    try:
        proc = subprocess.run(
            ["xattr", "-dr", "com.apple.quarantine", str(lib_dir)],
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
            **subprocess_no_window_kwargs(),
        )
        return proc.returncode == 0
    except (OSError, subprocess.SubprocessError):
        return False


def _adhoc_codesign_dylibs(lib_dir: Path) -> list[str]:
    """Ad-hoc sign all `*.dylib` files in `lib_dir` via `codesign --force --sign -`."""
    signed: list[str] = []
    for dylib in sorted(lib_dir.glob("*.dylib")):
        try:
            proc = subprocess.run(
                ["codesign", "--force", "--sign", "-", str(dylib)],
                capture_output=True,
                text=True,
                timeout=15,
                check=False,
                **subprocess_no_window_kwargs(),
            )
            if proc.returncode == 0:
                signed.append(dylib.name)
            else:
                logger.warning("codesign failed for %s: %s", dylib, proc.stderr.strip())
        except (OSError, subprocess.SubprocessError) as exc:
            logger.warning("codesign invocation failed for %s: %s", dylib, exc)
    return signed


def _load_macos(
    lib_dir: Path,
    lib_path: Path,
    platform_info: PlatformInfo,
) -> tuple[ctypes.CDLL, Any]:
    rtld_global = getattr(ctypes, "RTLD_GLOBAL", 0)
    quarantine_cleared = _clear_macos_quarantine(lib_dir)
    codesign_retried = False

    try:
        return ctypes.CDLL(str(lib_path), mode=rtld_global), None
    except OSError as first_exc:
        if _is_macos_codesign_error(str(first_exc)):
            codesign_retried = True
            logger.warning(
                "macOS code signature error loading %s; attempting ad-hoc codesign retry",
                lib_path,
            )
            _adhoc_codesign_dylibs(lib_dir)
            try:
                return ctypes.CDLL(str(lib_path), mode=rtld_global), None
            except OSError as retry_exc:
                first_exc = retry_exc

        diag = diagnose_macos_failure(
            lib_path,
            first_exc,
            platform_info,
            quarantine_cleared=quarantine_cleared,
            codesign_retried=codesign_retried,
        )
        raise MaacpError(
            ErrorCode.CORE_LOAD_FAILED,
            f"Failed to load MaaCore on macOS from {lib_path}: {first_exc}",
            details={
                "lib_dir": str(lib_dir),
                "lib_path": str(lib_path),
                "platform_diagnosis": diag,
            },
            hint=diag["advice"],
        ) from first_exc


def load_core(
    lib_dir: str | Path,
    *,
    platform_info: PlatformInfo | None = None,
) -> CoreLibrary:
    """Load `libMaaCore` from `lib_dir`, bind all non-Win32 symbols, and return `CoreLibrary`.

    Raises `MaacpError(ErrorCode.CORE_LOAD_FAILED)` with `details["platform_diagnosis"]`
    on missing files, OS loader failures, or missing required ABI symbols.
    """
    pinfo = platform_info or get_platform_info()
    resolved_dir, lib_path = resolve_core_library_path(lib_dir, pinfo)

    if not lib_path.is_file():
        diag: dict[str, Any] = {
            "os": pinfo.os_name,
            "arch": pinfo.arch,
            "lib_dir": str(resolved_dir),
            "lib_path": str(lib_path),
            "error": f"Shared library file not found: {lib_path}",
            "advice": (
                f"Expected {pinfo.maacore_lib_name} under {resolved_dir}. "
                "Run `maacp install` or pass a valid `--core-dir` / `MAACP_CORE_DIR`."
            ),
        }
        raise MaacpError(
            ErrorCode.CORE_LOAD_FAILED,
            f"MaaCore library not found: {lib_path}",
            details={
                "lib_dir": str(resolved_dir),
                "lib_path": str(lib_path),
                "platform_diagnosis": diag,
            },
            hint=diag["advice"],
        )

    if pinfo.is_windows:
        dll, dll_dir_handle = _load_windows(resolved_dir, lib_path, pinfo)
    elif pinfo.is_macos:
        dll, dll_dir_handle = _load_macos(resolved_dir, lib_path, pinfo)
    else:
        dll, dll_dir_handle = _load_linux(resolved_dir, lib_path, pinfo)

    base_diag: dict[str, Any] = {
        "os": pinfo.os_name,
        "arch": pinfo.arch,
        "lib_dir": str(resolved_dir),
        "lib_path": str(lib_path),
    }
    try:
        return bind_core_library(
            dll,
            lib_path,
            dll_dir_handle=dll_dir_handle,
            platform_diagnosis=base_diag,
        )
    except Exception:
        if dll_dir_handle is not None:
            close_fn = getattr(dll_dir_handle, "close", None)
            if callable(close_fn):
                close_fn()
        raise


__all__ = [
    "diagnose_linux_failure",
    "diagnose_macos_failure",
    "diagnose_windows_failure",
    "load_core",
    "resolve_core_library_path",
]
