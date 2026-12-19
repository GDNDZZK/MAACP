# SPDX-License-Identifier: AGPL-3.0-only
"""MEmu (逍遥模拟器) detector.

Supports:
- Windows registry install path discovery (`Uninstall\\MEmu`, `Microvirt`)
- `adb.exe` discovery
- Default port range `21503 + 10*n` (n=0..9)
"""

from __future__ import annotations

from maacp.instance.emulators import (
    EmulatorDetectionBundle,
    RegistryReader,
    read_windows_registry_value,
    strip_windows_exe_path,
)
from maacp.util.platform import PlatformInfo, get_platform_info

MEMU_BASE_PORT = 21503
MEMU_PORT_STRIDE = 10
MEMU_MAX_INSTANCES = 10

MEMU_REGISTRY_KEYS: tuple[tuple[str, str, str], ...] = (
    (
        "HKLM",
        r"SOFTWARE\WOW6432Node\Microsoft\Windows\CurrentVersion\Uninstall\MEmu",
        "DisplayIcon",
    ),
    ("HKLM", r"SOFTWARE\Microsoft\Windows\CurrentVersion\Uninstall\MEmu", "DisplayIcon"),
    (
        "HKLM",
        r"SOFTWARE\WOW6432Node\Microsoft\Windows\CurrentVersion\Uninstall\MEmu",
        "InstallLocation",
    ),
    ("HKLM", r"SOFTWARE\Microvirt\MEmu", "InstallDir"),
)


def memu_default_ports() -> list[int]:
    """Return default MEmu ADB ports (`21503 + 10*n`, n=0..9)."""
    return [MEMU_BASE_PORT + MEMU_PORT_STRIDE * i for i in range(MEMU_MAX_INSTANCES)]


def is_memu_port(port: int) -> bool:
    """Return True if `port` belongs to MEmu's default ADB port sequence."""
    if port < MEMU_BASE_PORT:
        return False
    offset = port - MEMU_BASE_PORT
    return offset % MEMU_PORT_STRIDE == 0 and (offset // MEMU_PORT_STRIDE) < MEMU_MAX_INSTANCES


def find_memu_install_dir(
    *,
    registry_reader: RegistryReader = read_windows_registry_value,
) -> str | None:
    """Locate MEmu installation directory from the Windows Registry."""
    for hive, subkey, value_name in MEMU_REGISTRY_KEYS:
        raw = registry_reader(hive, subkey, value_name)
        if raw:
            resolved = strip_windows_exe_path(raw)
            if resolved:
                return resolved
    return None


def classify_memu_device(*, address: str, model: str | None, product: str | None) -> bool:
    """Return True if an ADB device entry matches MEmu markers or port."""
    text = f"{model or ''} {product or ''}".lower()
    if any(marker in text for marker in ("memu", "microvirt")):
        return True
    if ":" in address:
        host, port_s = address.rsplit(":", 1)
        if host in {"127.0.0.1", "localhost"} and port_s.isdigit():
            return is_memu_port(int(port_s))
    return False


async def detect_memu(
    *,
    platform_info: PlatformInfo | None = None,
    registry_reader: RegistryReader = read_windows_registry_value,
) -> EmulatorDetectionBundle:
    """Detect MEmu instances on Windows."""
    plat = platform_info or get_platform_info()
    if not plat.is_windows:
        return EmulatorDetectionBundle()

    adb_paths: list[str] = []
    install_dir = find_memu_install_dir(registry_reader=registry_reader)
    if install_dir:
        sep = "\\" if "\\" in install_dir and "/" not in install_dir else "/"
        base = install_dir.rstrip("/\\")
        adb_paths.append(f"{base}{sep}adb.exe")

    probe_targets = [("127.0.0.1", port, "MEmu") for port in memu_default_ports()]
    return EmulatorDetectionBundle(
        candidates=[],
        adb_candidates=adb_paths,
        probe_targets=[(h, p, "MEmu") for h, p, _ in probe_targets],
    )


__all__ = [
    "MEMU_BASE_PORT",
    "MEMU_MAX_INSTANCES",
    "MEMU_PORT_STRIDE",
    "MEMU_REGISTRY_KEYS",
    "classify_memu_device",
    "detect_memu",
    "find_memu_install_dir",
    "is_memu_port",
    "memu_default_ports",
]
