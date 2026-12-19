# SPDX-License-Identifier: AGPL-3.0-only
"""Emulator detector registry, shared candidate types, and platform helpers.

Strictly aligned with ARCHITECTURE.md §5.3 and MCP_SPEC.md §2.1.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import sys
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Literal

from maacp.util.platform import PlatformInfo, get_platform_info
from maacp.util.proc import subprocess_no_window_kwargs

_LOG = logging.getLogger("maacp.instance.emulators")

EmulatorName = Literal[
    "MuMuEmulator12",
    "LDPlayer",
    "BlueStacks",
    "Nox",
    "MEmu",
    "Waydroid",
    "Redroid",
    "PlayCover",
]

# Async subprocess runner signature: (argv: list[str], timeout_s: float) -> (rc, stdout, stderr)
CommandRunner = Callable[[list[str], float], Awaitable[tuple[int, str, str]]]

# Windows registry reader signature: (hive: str, subkey: str, value_name: str) -> str | None
RegistryReader = Callable[[str, str, str], str | None]


@dataclass(frozen=True, slots=True)
class EmulatorCandidate:
    """Candidate emulator endpoint discovered via config, CLI, registry, or port table."""

    emulator: EmulatorName
    address: str
    port: int | None = None
    name: str | None = None
    index: int | None = None
    install_dir: str | None = None
    adb_candidates: tuple[str, ...] = ()
    suggested_config: str = "General"
    suggested_touch_mode: str = "maatouch"
    extras: dict[str, Any] | None = None
    running: bool | None = None
    extra_addresses: tuple[str, ...] = field(default_factory=tuple)

    def all_addresses(self) -> tuple[str, ...]:
        """Return primary address followed by any alias addresses (e.g. `emulator-5554`)."""
        if not self.extra_addresses:
            return (self.address,)
        return (self.address, *self.extra_addresses)


@dataclass(frozen=True, slots=True)
class EmulatorDetectionBundle:
    """Aggregated detection output from all platform-relevant emulator detectors."""

    candidates: list[EmulatorCandidate] = field(default_factory=list)
    adb_candidates: list[str] = field(default_factory=list)
    probe_targets: list[tuple[str, int, EmulatorName]] = field(default_factory=list)


async def run_subprocess_text(argv: list[str], timeout_s: float = 5.0) -> tuple[int, str, str]:
    """Run an external helper command safely without shell and return `(rc, stdout, stderr)`."""
    if not isinstance(argv, list) or not argv:
        raise TypeError("argv must be a non-empty list[str]")
    try:
        proc = await asyncio.create_subprocess_exec(
            *argv,
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            **subprocess_no_window_kwargs(),
        )
    except OSError as exc:
        _LOG.debug("Failed to spawn helper %r: %s", argv, exc)
        return (-1, "", str(exc))

    try:
        stdout_b, stderr_b = await asyncio.wait_for(proc.communicate(), timeout=timeout_s)
    except TimeoutError:
        with contextlib.suppress(ProcessLookupError, OSError):
            proc.terminate()
        try:
            await asyncio.wait_for(proc.wait(), timeout=1.0)
        except TimeoutError:
            with contextlib.suppress(ProcessLookupError, OSError):
                proc.kill()
            with contextlib.suppress(TimeoutError, OSError):
                await asyncio.wait_for(proc.wait(), timeout=1.0)
        return (-1, "", f"timeout after {timeout_s:.1f}s")

    rc = proc.returncode if proc.returncode is not None else -1
    return (
        rc,
        stdout_b.decode("utf-8", errors="replace"),
        stderr_b.decode("utf-8", errors="replace"),
    )


def read_windows_registry_value(hive: str, subkey: str, value_name: str) -> str | None:
    """Read a string value from the Windows Registry; returns None on non-Windows or miss."""
    if sys.platform != "win32":
        return None
    try:
        import winreg  # type: ignore[import-not-found]
    except ImportError:
        return None

    hive_map = {
        "HKLM": winreg.HKEY_LOCAL_MACHINE,
        "HKEY_LOCAL_MACHINE": winreg.HKEY_LOCAL_MACHINE,
        "HKCU": winreg.HKEY_CURRENT_USER,
        "HKEY_CURRENT_USER": winreg.HKEY_CURRENT_USER,
    }
    root = hive_map.get(hive.upper())
    if root is None:
        return None
    try:
        with winreg.OpenKey(root, subkey) as key:
            val, _ = winreg.QueryValueEx(key, value_name)
            if isinstance(val, str):
                return val.strip()
            return str(val).strip()
    except OSError:
        return None


def strip_windows_exe_path(raw_value: str) -> str:
    """Extract the parent directory from a registry `DisplayIcon` / `UninstallString` value."""
    cleaned = raw_value.strip()
    if not cleaned:
        return ""
    if cleaned.startswith('"'):
        end_quote = cleaned.find('"', 1)
        if end_quote > 1:
            cleaned = cleaned[1:end_quote]
    if "," in cleaned and cleaned.rsplit(",", 1)[1].lstrip("-").isdigit():
        cleaned = cleaned.rsplit(",", 1)[0]
    cleaned = cleaned.strip().strip('"')
    # Normalize Windows path separators cleanly even when parsing on POSIX tests
    if "\\" in cleaned and "/" not in cleaned:
        parts = cleaned.rstrip("\\").rsplit("\\", 1)
        if len(parts) == 2 and parts[1].lower().endswith(".exe"):
            return parts[0]
        return cleaned.rstrip("\\")
    p = Path(cleaned)
    if p.suffix.lower() == ".exe":
        return str(p.parent)
    return cleaned.rstrip("/\\")


async def detect_all_emulators(
    *,
    platform_info: PlatformInfo | None = None,
    runner: CommandRunner | None = None,
    registry_reader: RegistryReader | None = None,
) -> EmulatorDetectionBundle:
    """Run all platform-relevant emulator detectors and aggregate results."""
    from maacp.instance.emulators.bluestacks import detect_bluestacks
    from maacp.instance.emulators.ldplayer import detect_ldplayer
    from maacp.instance.emulators.memu import detect_memu
    from maacp.instance.emulators.mumu import detect_mumu
    from maacp.instance.emulators.nox import detect_nox
    from maacp.instance.emulators.playcover import detect_playcover
    from maacp.instance.emulators.redroid import detect_redroid
    from maacp.instance.emulators.waydroid import detect_waydroid

    plat = platform_info or get_platform_info()
    cmd_runner = runner or run_subprocess_text
    reg_reader = registry_reader or read_windows_registry_value

    bundles = await asyncio.gather(
        detect_mumu(platform_info=plat, runner=cmd_runner, registry_reader=reg_reader),
        detect_ldplayer(platform_info=plat, runner=cmd_runner, registry_reader=reg_reader),
        detect_bluestacks(platform_info=plat, runner=cmd_runner, registry_reader=reg_reader),
        detect_nox(platform_info=plat, registry_reader=reg_reader),
        detect_memu(platform_info=plat, registry_reader=reg_reader),
        detect_waydroid(platform_info=plat, runner=cmd_runner),
        detect_redroid(platform_info=plat),
        detect_playcover(platform_info=plat),
    )

    candidates: list[EmulatorCandidate] = []
    adb_candidates: list[str] = []
    probe_targets: list[tuple[str, int, EmulatorName]] = []
    seen_adb: set[str] = set()
    seen_probe: set[tuple[str, int]] = set()

    for bundle in bundles:
        candidates.extend(bundle.candidates)
        for adb_path in bundle.adb_candidates:
            if adb_path and adb_path not in seen_adb:
                seen_adb.add(adb_path)
                adb_candidates.append(adb_path)
        for host, port, emu in bundle.probe_targets:
            key = (host, port)
            if key not in seen_probe:
                seen_probe.add(key)
                probe_targets.append((host, port, emu))

    return EmulatorDetectionBundle(
        candidates=candidates,
        adb_candidates=adb_candidates,
        probe_targets=probe_targets,
    )


__all__ = [
    "CommandRunner",
    "EmulatorCandidate",
    "EmulatorDetectionBundle",
    "EmulatorName",
    "RegistryReader",
    "detect_all_emulators",
    "read_windows_registry_value",
    "run_subprocess_text",
    "strip_windows_exe_path",
]
