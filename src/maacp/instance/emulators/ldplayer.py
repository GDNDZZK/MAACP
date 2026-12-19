# SPDX-License-Identifier: AGPL-3.0-only
"""LDPlayer (雷电模拟器) detector and `ldconsole list2` parser.

Supports:
- Windows registry install path discovery (`LDPlayer9`, `dnplayer2`, etc.)
- `ldconsole.exe list2` CSV parsing (`index,title,top_hwnd,bind_hwnd,started,pid,vbox_pid,...`)
- `LDPlayer` connection extras generation (`{path, index, pid}`)
- Default ADB port mapping `5555 + 2*n` and `emulator-{5554 + 2*n}`
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from maacp.instance.emulators import (
    CommandRunner,
    EmulatorCandidate,
    EmulatorDetectionBundle,
    RegistryReader,
    read_windows_registry_value,
    run_subprocess_text,
    strip_windows_exe_path,
)
from maacp.util.platform import PlatformInfo, get_platform_info

LDPLAYER_BASE_PORT = 5555
LDPLAYER_PORT_STRIDE = 2
LDPLAYER_MAX_INSTANCES = 16

LDPLAYER_REGISTRY_KEYS: tuple[tuple[str, str, str], ...] = (
    ("HKCU", r"Software\leidian\LDPlayer9", "InstallDir"),
    ("HKCU", r"Software\leidian\LDPlayer64", "InstallDir"),
    ("HKCU", r"Software\leidian\LDPlayer", "InstallDir"),
    ("HKCU", r"Software\ChangZhi\dnplayer2", "InstallDir"),
    (
        "HKLM",
        r"SOFTWARE\WOW6432Node\Microsoft\Windows\CurrentVersion\Uninstall\LDPlayer9",
        "DisplayIcon",
    ),
    ("HKLM", r"SOFTWARE\Microsoft\Windows\CurrentVersion\Uninstall\LDPlayer9", "DisplayIcon"),
)


def ldplayer_default_ports() -> list[int]:
    """Return default LDPlayer ADB ports (`5555 + 2*n`, n=0..15)."""
    return [LDPLAYER_BASE_PORT + LDPLAYER_PORT_STRIDE * i for i in range(LDPLAYER_MAX_INSTANCES)]


def ldplayer_port_for_index(index: int) -> int:
    """Compute ADB TCP port for LDPlayer instance `index`."""
    return LDPLAYER_BASE_PORT + LDPLAYER_PORT_STRIDE * index


def ldplayer_emulator_serial(index: int) -> str:
    """Compute Android `emulator-<console_port>` serial for LDPlayer instance `index`."""
    return f"emulator-{5554 + 2 * index}"


def build_ldplayer_extras(install_dir: str, index: int, pid: int) -> dict[str, Any]:
    """Build `AsstSetConnectionExtras` payload for LDPlayer (ARCHITECTURE.md §5.3)."""
    return {
        "name": "LDPlayer",
        "json": {
            "path": install_dir,
            "index": index,
            "pid": pid,
        },
    }


def find_ldplayer_install_dir(
    *,
    registry_reader: RegistryReader = read_windows_registry_value,
) -> str | None:
    """Locate LDPlayer installation directory from the Windows Registry."""
    for hive, subkey, value_name in LDPLAYER_REGISTRY_KEYS:
        raw = registry_reader(hive, subkey, value_name)
        if raw:
            resolved = strip_windows_exe_path(raw)
            if resolved:
                return resolved
    return None


def parse_ldconsole_list2(
    stdout: str,
    *,
    install_dir: str,
) -> list[EmulatorCandidate]:
    """Parse `ldconsole.exe list2` output into `EmulatorCandidate` entries.

    Expected CSV columns per line:
    `index,title,top_hwnd,bind_hwnd,android_started,pid,vbox_pid[,width,height,dpi]`
    """
    sep = "\\" if "\\" in install_dir and "/" not in install_dir else "/"
    base = install_dir.rstrip("/\\")
    adb_exe = f"{base}{sep}adb.exe"
    candidates: list[EmulatorCandidate] = []

    for raw_line in stdout.splitlines():
        line = raw_line.strip()
        if not line:
            continue
        parts = [p.strip() for p in line.split(",")]
        if len(parts) < 6:
            continue
        try:
            index = int(parts[0])
            android_started = int(parts[4]) == 1
            pid = int(parts[5])
        except ValueError:
            continue

        title = parts[1] or f"LDPlayer-{index}"
        port = ldplayer_port_for_index(index)
        emu_serial = ldplayer_emulator_serial(index)

        candidates.append(
            EmulatorCandidate(
                emulator="LDPlayer",
                address=f"127.0.0.1:{port}",
                port=port,
                name=title,
                index=index,
                install_dir=install_dir,
                adb_candidates=(adb_exe,),
                suggested_config="General",
                suggested_touch_mode="maatouch",
                extras=build_ldplayer_extras(install_dir, index, pid),
                running=android_started,
                extra_addresses=(emu_serial,),
            )
        )

    return candidates


def classify_ldplayer_device(*, address: str, model: str | None, product: str | None) -> bool:
    """Return True if an ADB device entry matches LDPlayer markers."""
    text = f"{model or ''} {product or ''}".lower()
    return any(marker in text for marker in ("ldplayer", "leidian", "changzhi"))


async def detect_ldplayer(
    *,
    platform_info: PlatformInfo | None = None,
    runner: CommandRunner = run_subprocess_text,
    registry_reader: RegistryReader = read_windows_registry_value,
) -> EmulatorDetectionBundle:
    """Detect LDPlayer instances on Windows."""
    plat = platform_info or get_platform_info()
    if not plat.is_windows:
        return EmulatorDetectionBundle()

    candidates: list[EmulatorCandidate] = []
    adb_paths: list[str] = []
    probe_targets: list[tuple[str, int, str]] = []

    install_dir = find_ldplayer_install_dir(registry_reader=registry_reader)
    if install_dir:
        sep = "\\" if "\\" in install_dir and "/" not in install_dir else "/"
        base = install_dir.rstrip("/\\")
        adb_paths.append(f"{base}{sep}adb.exe")
        ldconsole = f"{base}{sep}ldconsole.exe"
        if Path(ldconsole).is_file() or runner is not run_subprocess_text:
            rc, stdout, _ = await runner([ldconsole, "list2"], 5.0)
            if rc == 0 and stdout.strip():
                candidates.extend(parse_ldconsole_list2(stdout, install_dir=install_dir))

    for port in ldplayer_default_ports():
        probe_targets.append(("127.0.0.1", port, "LDPlayer"))
    for cand in candidates:
        if cand.port is not None:
            probe_targets.append(("127.0.0.1", cand.port, "LDPlayer"))

    return EmulatorDetectionBundle(
        candidates=candidates,
        adb_candidates=adb_paths,
        probe_targets=[(h, p, "LDPlayer") for h, p, _ in probe_targets],
    )


__all__ = [
    "LDPLAYER_BASE_PORT",
    "LDPLAYER_MAX_INSTANCES",
    "LDPLAYER_PORT_STRIDE",
    "LDPLAYER_REGISTRY_KEYS",
    "build_ldplayer_extras",
    "classify_ldplayer_device",
    "detect_ldplayer",
    "find_ldplayer_install_dir",
    "ldplayer_default_ports",
    "ldplayer_emulator_serial",
    "ldplayer_port_for_index",
    "parse_ldconsole_list2",
]
