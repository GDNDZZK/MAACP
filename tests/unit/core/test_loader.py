# SPDX-License-Identifier: AGPL-3.0-only
"""Unit tests for cross-platform `maacp.core.loader` and failure diagnostics."""

from __future__ import annotations

import ctypes
import subprocess
from pathlib import Path
from typing import Any

import pytest

from maacp.core import loader
from maacp.core.binding import CORE_SYMBOL_SPECS
from maacp.errors import ErrorCode, MaacpError
from maacp.util.platform import PlatformInfo


class _DummyFunc:
    def __init__(self, result: Any = 1) -> None:
        self.argtypes: list[Any] | None = None
        self.restype: Any = None
        self._result = result

    def __call__(self, *_args: Any) -> Any:
        return self._result


class _DummyDll:
    def __init__(self) -> None:
        for spec in CORE_SYMBOL_SPECS:
            if spec.name == "AsstGetVersion":
                setattr(self, spec.name, _DummyFunc(b"v6.23.5-dummy"))
            elif spec.name == "AsstGetNullSize":
                setattr(self, spec.name, _DummyFunc((1 << 64) - 1))
            else:
                setattr(self, spec.name, _DummyFunc(1))


def test_resolve_core_library_path_direct_nested_and_file(tmp_path: Path) -> None:
    linux = PlatformInfo("linux", "x64")
    # Nested <dir>/lib/libMaaCore.so
    nested_lib = tmp_path / "pkg" / "lib" / "libMaaCore.so"
    nested_lib.parent.mkdir(parents=True)
    nested_lib.write_bytes(b"ELF")

    resolved_dir, resolved_path = loader.resolve_core_library_path(tmp_path / "pkg", linux)
    assert resolved_dir == nested_lib.parent.resolve()
    assert resolved_path == nested_lib.resolve()

    # Explicit file path
    resolved_dir2, resolved_path2 = loader.resolve_core_library_path(nested_lib, linux)
    assert resolved_dir2 == nested_lib.parent.resolve()
    assert resolved_path2 == nested_lib.resolve()


def test_load_core_missing_file_raises_core_load_failed(tmp_path: Path) -> None:
    with pytest.raises(MaacpError) as exc_info:
        loader.load_core(tmp_path, platform_info=PlatformInfo("linux", "x64"))
    err = exc_info.value
    assert err.code is ErrorCode.CORE_LOAD_FAILED
    assert err.details is not None
    assert "platform_diagnosis" in err.details
    assert err.details["platform_diagnosis"]["os"] == "linux"


def test_linux_loader_glibc_and_ldd_diagnosis(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    lib_file = tmp_path / "libMaaCore.so"
    lib_file.write_bytes(b"not-a-real-so")

    def fake_cdll(path: str, mode: int = 0) -> Any:
        raise OSError(f"{path}: version `GLIBC_2.38' not found (required by {path})")

    def fake_run(cmd: list[str], **_kwargs: Any) -> subprocess.CompletedProcess[str]:
        if cmd[0] == "ldd":
            return subprocess.CompletedProcess(
                cmd,
                0,
                stdout="\tlibonnxruntime.so.1 => not found\n\tlibc.so.6 => /lib/libc.so.6\n",
                stderr="",
            )
        return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

    monkeypatch.setattr(ctypes, "CDLL", fake_cdll)
    monkeypatch.setattr(subprocess, "run", fake_run)
    monkeypatch.setattr(loader, "_get_linux_glibc_version", lambda: "glibc 2.35")

    with pytest.raises(MaacpError) as exc_info:
        loader.load_core(tmp_path, platform_info=PlatformInfo("linux", "x64"))

    err = exc_info.value
    assert err.code is ErrorCode.CORE_LOAD_FAILED
    assert err.details is not None
    diag = err.details["platform_diagnosis"]
    assert diag["os"] == "linux"
    assert diag["glibc_version"] == "glibc 2.35"
    assert diag["required_glibc"] == ["GLIBC_2.38"]
    assert diag["missing_dependencies"] == ["libonnxruntime.so.1"]
    assert "GLIBC_2.38" in diag["advice"]


def test_linux_loader_preloads_sibling_so_and_retries(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    (tmp_path / "libdep.so.1").write_bytes(b"dep")
    lib_file = tmp_path / "libMaaCore.so"
    lib_file.write_bytes(b"core")

    calls: list[tuple[str, int]] = []
    dep_loaded = [False]

    def fake_cdll(path: str, mode: int = 0) -> Any:
        calls.append((Path(path).name, mode))
        if Path(path).name == "libdep.so.1":
            dep_loaded[0] = True
            return object()
        if not dep_loaded[0]:
            raise OSError("libdep.so.1: cannot open shared object file")
        return _DummyDll()

    monkeypatch.setattr(ctypes, "CDLL", fake_cdll)
    lib = loader.load_core(tmp_path, platform_info=PlatformInfo("linux", "x64"))
    assert lib.get_version() == "v6.23.5-dummy"
    assert calls[0][0] == "libMaaCore.so"
    assert calls[1][0] == "libdep.so.1"
    assert calls[2][0] == "libMaaCore.so"
    assert all(mode == getattr(ctypes, "RTLD_GLOBAL", 0) for _, mode in calls)


def test_windows_loader_calls_add_dll_directory_set_dll_dir_and_winmode(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    lib_file = tmp_path / "MaaCore.dll"
    lib_file.write_bytes(b"MZ")

    events: list[tuple[str, Any]] = []

    class _DirHandle:
        def __init__(self) -> None:
            self.closed = False

        def close(self) -> None:
            self.closed = True

    dir_handle = _DirHandle()

    def fake_add_dll_dir(path: str) -> _DirHandle:
        events.append(("add_dll_directory", path))
        return dir_handle

    class _FakeKernel32:
        class _SetDllDirectoryW:
            def __init__(self) -> None:
                self.argtypes: list[Any] = []
                self.restype: Any = None
            def __call__(self, path: str) -> int:
                events.append(("SetDllDirectoryW", path))
                return 1

        SetDllDirectoryW = _SetDllDirectoryW()

    def fake_windll(path: str, **kwargs: Any) -> Any:
        events.append(("WinDLL", (path, kwargs)))
        if path == "kernel32":
            return _FakeKernel32()
        return _DummyDll()

    monkeypatch.setattr(loader.os, "add_dll_directory", fake_add_dll_dir, raising=False)
    monkeypatch.setattr(ctypes, "WinDLL", fake_windll, raising=False)

    lib = loader.load_core(tmp_path, platform_info=PlatformInfo("windows", "x64"))
    assert lib.get_version() == "v6.23.5-dummy"
    assert events[0][0] == "add_dll_directory"
    assert events[1][0] == "WinDLL" and events[1][1][0] == "kernel32"
    assert events[2][0] == "SetDllDirectoryW"
    assert events[3][0] == "WinDLL" and events[3][1][1].get("winmode") == 0x8

    lib.close()
    assert dir_handle.closed is True


def test_windows_loader_winerror_126_vc_runtime_diagnosis(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    lib_file = tmp_path / "MaaCore.dll"
    lib_file.write_bytes(b"MZ")

    def fake_windll(path: str, **_kwargs: Any) -> Any:
        if path == "kernel32":
            raise OSError("skip")
        err = OSError("Could not find module 'MaaCore.dll' (MSVCP140.dll missing)")
        err.winerror = 126  # type: ignore[attr-defined]
        raise err

    monkeypatch.setattr(ctypes, "WinDLL", fake_windll, raising=False)
    monkeypatch.setattr(
        loader,
        "_check_windows_vc_runtime",
        lambda _arch: {
            "registry_key": r"HKLM\SOFTWARE\Microsoft\VisualStudio\14.0\VC\Runtimes\X64",
            "vc_runtime_installed": False,
            "vc_runtime_version": None,
            "missing_vc_dlls": ["MSVCP140.dll"],
        },
    )

    with pytest.raises(MaacpError) as exc_info:
        loader.load_core(tmp_path, platform_info=PlatformInfo("windows", "x64"))

    err = exc_info.value
    assert err.code is ErrorCode.CORE_LOAD_FAILED
    assert err.details is not None
    diag = err.details["platform_diagnosis"]
    assert diag["winerror"] == 126
    assert diag["missing_vc_runtime"] is True
    assert "Visual C++" in diag["advice"]


def test_macos_loader_xattr_and_codesign_retry(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    lib_file = tmp_path / "libMaaCore.dylib"
    dep_file = tmp_path / "libonnxruntime.dylib"
    lib_file.write_bytes(b"mach-o")
    dep_file.write_bytes(b"mach-o")

    cmds: list[list[str]] = []
    attempts = [0]

    def fake_run(cmd: list[str], **_kwargs: Any) -> subprocess.CompletedProcess[str]:
        cmds.append(cmd)
        return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

    def fake_cdll(_path: str, mode: int = 0) -> Any:
        attempts[0] += 1
        if attempts[0] == 1:
            raise OSError("dlopen: code signature invalid for libMaaCore.dylib")
        return _DummyDll()

    monkeypatch.setattr(subprocess, "run", fake_run)
    monkeypatch.setattr(ctypes, "CDLL", fake_cdll)

    lib = loader.load_core(tmp_path, platform_info=PlatformInfo("macos", "arm64"))
    assert lib.get_version() == "v6.23.5-dummy"
    assert attempts[0] == 2
    assert cmds[0][:3] == ["xattr", "-dr", "com.apple.quarantine"]
    codesign_cmds = [c for c in cmds if c[0] == "codesign"]
    assert len(codesign_cmds) == 2
    assert all(c[:4] == ["codesign", "--force", "--sign", "-"] for c in codesign_cmds)


def test_macos_loader_failure_reports_diagnosis(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    lib_file = tmp_path / "libMaaCore.dylib"
    lib_file.write_bytes(b"mach-o")

    monkeypatch.setattr(
        subprocess,
        "run",
        lambda cmd, **_kw: subprocess.CompletedProcess(cmd, 0, stdout="", stderr=""),
    )

    def always_fail(_path: str, mode: int = 0) -> Any:
        raise OSError("not valid for use in process: library validation failed")

    monkeypatch.setattr(ctypes, "CDLL", always_fail)

    with pytest.raises(MaacpError) as exc_info:
        loader.load_core(tmp_path, platform_info=PlatformInfo("macos", "arm64"))

    err = exc_info.value
    assert err.code is ErrorCode.CORE_LOAD_FAILED
    assert err.details is not None
    diag = err.details["platform_diagnosis"]
    assert diag["os"] == "macos"
    assert diag["codesign_retried"] is True
    assert diag["codesign_error"] is True
