# SPDX-License-Identifier: AGPL-3.0-only
"""Click CLI command `maacp doctor` for environment, Core, ADB, emulator, and daemon diagnostics.

Implements ARCHITECTURE.md §4.4, §5.3, §6 and IMPLEMENTATION_PLAN.md §3 W9.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import os
import shutil
import socket
import stat
import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Literal

import click

from maacp._version import __version__
from maacp.config import Settings
from maacp.core.install.core_pkg import run_core_selftest
from maacp.core.install.manager import InstallManager
from maacp.core.loader import _check_windows_vc_runtime, _get_linux_glibc_version
from maacp.daemon.client import DaemonControlClient
from maacp.daemon.lifecycle import (
    _socket_family_for_host,
    is_daemon_alive,
    resolve_daemon_token,
)
from maacp.errors import CliExitCode, MaacpError
from maacp.instance.adb import AdbHelper
from maacp.instance.discover import discover_devices
from maacp.instance.emulators import detect_all_emulators
from maacp.util.platform import PlatformInfo, get_platform_info

CheckStatus = Literal["ok", "warn", "fail"]


@dataclass(slots=True)
class DoctorCheck:
    """Result of a single diagnostic check executed by `maacp doctor`."""

    name: str
    status: CheckStatus
    summary: str
    details: dict[str, Any] = field(default_factory=dict)
    hint: str | None = None

    def to_dict(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "name": self.name,
            "status": self.status,
            "summary": self.summary,
            "details": self.details,
        }
        if self.hint:
            payload["hint"] = self.hint
        return payload


def _check_python(plat: PlatformInfo) -> DoctorCheck:
    ver = sys.version_info
    ver_str = f"{ver.major}.{ver.minor}.{ver.micro}"
    ok = (ver.major, ver.minor) >= (3, 11)
    return DoctorCheck(
        name="python",
        status="ok" if ok else "fail",
        summary=f"Python {ver_str} ({plat.os_name}/{plat.arch})",
        details={
            "version": ver_str,
            "executable": sys.executable,
            "os": plat.os_name,
            "arch": plat.arch,
            "maacp_version": __version__,
        },
        hint=None if ok else "MAACP requires Python >= 3.11.",
    )


def _check_platform_runtime(plat: PlatformInfo) -> DoctorCheck:
    if plat.is_linux:
        glibc = _get_linux_glibc_version()
        return DoctorCheck(
            name="platform_runtime",
            status="ok" if glibc else "warn",
            summary=f"Linux glibc: {glibc or 'unknown (musl or non-glibc?)'}",
            details={"os": "linux", "arch": plat.arch, "glibc": glibc},
            hint=(
                None
                if glibc
                else "MaaCore Linux 预编译包依赖 glibc；若为 musl/Alpine 环境可能无法直接加载。"
            ),
        )
    if plat.is_windows:
        vc_info = _check_windows_vc_runtime(plat.arch)
        installed = vc_info.get("vc_runtime_installed")
        missing_dlls = vc_info.get("missing_vc_dlls") or []
        if installed is False or missing_dlls:
            return DoctorCheck(
                name="platform_runtime",
                status="warn",
                summary="Microsoft Visual C++ 2015-2022 Redistributable not detected",
                details=vc_info,
                hint=(
                    f"请安装 Microsoft Visual C++ 2015-2022 Redistributable ({plat.arch})，"
                    "否则加载 MaaCore.dll 可能报 WinError 126。"
                ),
            )
        return DoctorCheck(
            name="platform_runtime",
            status="ok",
            summary=f"VC++ runtime detected ({vc_info.get('vc_runtime_version') or 'installed'})",
            details=vc_info,
        )
    # macOS
    has_xattr = shutil.which("xattr") is not None
    has_codesign = shutil.which("codesign") is not None
    return DoctorCheck(
        name="platform_runtime",
        status="ok" if (has_xattr and has_codesign) else "warn",
        summary=(
            f"macOS tools: xattr={'yes' if has_xattr else 'no'}, "
            f"codesign={'yes' if has_codesign else 'no'}"
        ),
        details={"os": "macos", "arch": plat.arch, "xattr": has_xattr, "codesign": has_codesign},
        hint=(
            None
            if (has_xattr and has_codesign)
            else (
                "建议安装 Xcode Command Line Tools (`xcode-select --install`) "
                "以支持 dylib ad-hoc 签名。"
            )
        ),
    )


def _check_data_dir(settings: Settings) -> DoctorCheck:
    paths = settings.paths
    details: dict[str, Any] = {"home": str(paths.home)}
    try:
        paths.ensure_base_dirs()
        probe = paths.run_dir / f".doctor-write-probe-{os.getpid()}"
        probe.write_text("ok", encoding="utf-8")
        probe.unlink(missing_ok=True)
    except OSError as exc:
        return DoctorCheck(
            name="data_dir",
            status="fail",
            summary=f"Data directory is not writable: {paths.home}",
            details={**details, "error": str(exc)},
            hint="请检查数据目录权限，或通过 --data-dir / MAACP_HOME 指定可写目录。",
        )

    token_mode_ok = True
    if os.name == "posix" and paths.token_file.is_file():
        mode = stat.S_IMODE(paths.token_file.stat().st_mode)
        details["token_mode"] = oct(mode)
        if mode & 0o077:
            token_mode_ok = False

    if not token_mode_ok:
        return DoctorCheck(
            name="data_dir",
            status="warn",
            summary=(
                f"Data directory writable ({paths.home}), "
                "but token file permissions are too open"
            ),
            details=details,
            hint=f"建议将 {paths.token_file} 权限设为 0600 (`chmod 600`)。",
        )

    return DoctorCheck(
        name="data_dir",
        status="ok",
        summary=f"Data directory writable: {paths.home}",
        details=details,
    )


async def _check_core(settings: Settings, *, run_selftest: bool = True) -> DoctorCheck:
    mgr = InstallManager(settings, settings.paths)
    status = mgr.current_status()
    if not status.get("installed"):
        return DoctorCheck(
            name="core",
            status="warn",
            summary="MaaCore is not installed",
            details=status,
            hint=(
                "运行 `maacp install` 下载安装 MaaCore 与 MaaResource，"
                "或设置 `--core-dir` / `MAACP_CORE_DIR`。"
            ),
        )

    lib_dir = mgr.resolve_core_lib_dir()
    if lib_dir is None:
        return DoctorCheck(
            name="core",
            status="fail",
            summary="MaaCore manifest exists, but shared library directory is missing",
            details=status,
            hint="运行 `maacp install` 重新安装 MaaCore。",
        )

    if not run_selftest:
        return DoctorCheck(
            name="core",
            status="ok",
            summary=f"MaaCore {status.get('version')} installed at {lib_dir}",
            details=status,
        )

    try:
        core_ver = await run_core_selftest(lib_dir)
    except MaacpError as exc:
        return DoctorCheck(
            name="core",
            status="fail",
            summary=f"MaaCore load self-test failed: {exc.message}",
            details={**status, "error": exc.to_dict()},
            hint=exc.hint or "检查系统依赖库或运行 `maacp install` 重装 Core。",
        )

    return DoctorCheck(
        name="core",
        status="ok",
        summary=f"MaaCore {status.get('version')} loaded cleanly (runtime={core_ver})",
        details={**status, "selftest_version": core_ver},
    )


async def _check_adb_and_emulators(
    settings: Settings,
    plat: PlatformInfo,
) -> tuple[DoctorCheck, DoctorCheck]:
    helper = AdbHelper(settings=settings, paths=settings.paths, platform_info=plat)
    try:
        emu_bundle = await detect_all_emulators(platform_info=plat)
    except Exception as exc:
        emu_bundle = None
        emu_err = str(exc)
    else:
        emu_err = None

    emu_adb_candidates = emu_bundle.adb_candidates if emu_bundle is not None else ()
    try:
        loc = helper.locate(emulator_candidates=emu_adb_candidates)
        version = await helper.version(adb_path=loc.path)
        adb_check = DoctorCheck(
            name="adb",
            status="ok",
            summary=f"ADB {version} at {loc.path} (source={loc.source})",
            details={"path": loc.path, "version": version, "source": loc.source},
        )
        adb_available = True
    except MaacpError as exc:
        adb_check = DoctorCheck(
            name="adb",
            status="warn",
            summary=f"ADB not found: {exc.message}",
            details=exc.details or {},
            hint=exc.hint,
        )
        adb_available = False

    if adb_available:
        try:
            disc = await discover_devices(
                settings=settings, paths=settings.paths, platform_info=plat
            )
            devices = disc.get("devices") or []
            emu_check = DoctorCheck(
                name="emulators",
                status="ok",
                summary=f"Discovered {len(devices)} device/emulator endpoint(s)",
                details={
                    "device_count": len(devices),
                    "devices": devices,
                    "available_configs": disc.get("available_configs", []),
                },
            )
            return adb_check, emu_check
        except MaacpError as exc:
            return adb_check, DoctorCheck(
                name="emulators",
                status="warn",
                summary=f"Device discovery encountered an error: {exc.message}",
                details=exc.details or {},
                hint=exc.hint,
            )

    if emu_bundle is not None:
        cands = len(emu_bundle.candidates)
        return adb_check, DoctorCheck(
            name="emulators",
            status="warn",
            summary=f"Detected {cands} emulator candidate(s) (ADB required for full discovery)",
            details={"candidate_count": cands, "error": emu_err},
            hint=adb_check.hint,
        )

    return adb_check, DoctorCheck(
        name="emulators",
        status="warn",
        summary=f"Emulator detection skipped: {emu_err or 'ADB unavailable'}",
        details={"error": emu_err},
    )


def _check_daemon_and_port(settings: Settings) -> tuple[DoctorCheck, DoctorCheck]:
    paths = settings.paths
    alive, state = is_daemon_alive(paths, check_http=True, cleanup_stale=True)

    daemon_details: dict[str, Any] = {"running": alive, "data_dir": str(paths.home)}
    if alive and state is not None:
        token = resolve_daemon_token(paths, state)
        if token:
            with (
                contextlib.suppress(MaacpError),
                DaemonControlClient(state.control_url, token, timeout_s=2.0) as client,
            ):
                daemon_details["status"] = client.status()
        daemon_check = DoctorCheck(
            name="daemon",
            status="ok",
            summary=f"Daemon running (pid={state.pid}, url={state.mcp_url})",
            details={
                **daemon_details,
                "pid": state.pid,
                "host": state.host,
                "port": state.port,
                "mcp_url": state.mcp_url,
            },
        )
    else:
        daemon_check = DoctorCheck(
            name="daemon",
            status="ok",
            summary="Daemon is not currently running",
            details=daemon_details,
            hint="运行 `maacp daemon start` 可启动常驻服务，或由 `maacp serve` 自动拉起。",
        )

    cfg_host = settings.daemon.host
    cfg_port = int(settings.daemon.port)
    if cfg_port == 0:
        port_check = DoctorCheck(
            name="port",
            status="ok",
            summary=f"Configured port is ephemeral ({cfg_host}:0)",
            details={"host": cfg_host, "port": 0, "ephemeral": True},
        )
        return port_check, daemon_check

    if alive and state is not None and state.port == cfg_port:
        port_check = DoctorCheck(
            name="port",
            status="ok",
            summary=(
                f"Port {cfg_host}:{cfg_port} is in use by active MAACP daemon (pid={state.pid})"
            ),
            details={"host": cfg_host, "port": cfg_port, "owned_by_daemon": True},
        )
        return port_check, daemon_check

    # Probe whether configured port is available to bind
    bind_host = cfg_host.strip("[]")
    sock = socket.socket(_socket_family_for_host(bind_host), socket.SOCK_STREAM)
    try:
        if os.name == "posix":
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        sock.bind((bind_host, cfg_port))
        port_check = DoctorCheck(
            name="port",
            status="ok",
            summary=f"Port {cfg_host}:{cfg_port} is available",
            details={"host": cfg_host, "port": cfg_port, "available": True},
        )
    except OSError as exc:
        port_check = DoctorCheck(
            name="port",
            status="warn",
            summary=f"Configured port {cfg_host}:{cfg_port} is occupied ({exc})",
            details={"host": cfg_host, "port": cfg_port, "available": False, "error": str(exc)},
            hint=(
                "可使用 `maacp daemon start --port 0` 或 "
                "`maacp config set daemon.port <port>` 更换端口。"
            ),
        )
    finally:
        with contextlib.suppress(OSError):
            sock.close()

    return port_check, daemon_check


async def run_doctor_checks(
    settings: Settings,
    *,
    platform_info: PlatformInfo | None = None,
    run_selftest: bool = True,
) -> dict[str, Any]:
    """Run all diagnostic checks and return a structured report."""
    plat = platform_info or get_platform_info()
    checks: list[DoctorCheck] = [
        _check_python(plat),
        _check_platform_runtime(plat),
        _check_data_dir(settings),
        await _check_core(settings, run_selftest=run_selftest),
    ]
    adb_check, emu_check = await _check_adb_and_emulators(settings, plat)
    port_check, daemon_check = _check_daemon_and_port(settings)
    checks.extend([adb_check, emu_check, port_check, daemon_check])

    has_fail = any(c.status == "fail" for c in checks)
    return {
        "ok": not has_fail,
        "version": __version__,
        "platform": {"os": plat.os_name, "arch": plat.arch},
        "checks": [c.to_dict() for c in checks],
    }


def format_doctor_human(report: dict[str, Any]) -> str:
    """Format a doctor report into readable `[OK]` / `[WARN]` / `[FAIL]` lines."""
    lines = [
        f"MAACP Doctor v{report.get('version')} "
        f"({report.get('platform', {}).get('os')}/{report.get('platform', {}).get('arch')})"
    ]
    for item in report.get("checks", []):
        tag = str(item.get("status", "ok")).upper()
        lines.append(f"  [{tag:4s}] {item.get('name')}: {item.get('summary')}")
        if item.get("hint"):
            lines.append(f"         Hint: {item['hint']}")
    overall = "HEALTHY" if report.get("ok") else "ISSUES FOUND"
    lines.append(f"Overall: {overall}")
    return "\n".join(lines)


@click.command(name="doctor")
@click.option(
    "--data-dir",
    type=click.Path(path_type=Path),
    default=None,
    help="Override MAACP_HOME data directory.",
)
@click.option(
    "--json",
    "json_output",
    is_flag=True,
    default=False,
    help="Emit machine-readable JSON output.",
)
def doctor_command(
    data_dir: Path | None,
    json_output: bool,
) -> None:
    """Inspect Python, Core runtime, ADB, emulators, data directory, port, and daemon health."""
    try:
        settings = Settings.load(data_dir=data_dir)
        report = asyncio.run(run_doctor_checks(settings))
    except MaacpError as exc:
        if json_output:
            click.echo(json.dumps(exc.to_envelope(), ensure_ascii=False, indent=2), err=True)
        else:
            click.echo(f"Error [{exc.code.value}]: {exc.message}", err=True)
        raise SystemExit(int(CliExitCode.ERROR)) from exc

    if json_output:
        click.echo(json.dumps(report, ensure_ascii=False, indent=2))
    else:
        click.echo(format_doctor_human(report))

    if not report["ok"]:
        raise SystemExit(int(CliExitCode.ERROR))


doctor = doctor_command

__all__ = [
    "CheckStatus",
    "DoctorCheck",
    "doctor",
    "doctor_command",
    "format_doctor_human",
    "run_doctor_checks",
]
