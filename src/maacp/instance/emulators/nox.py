# SPDX-License-Identifier: AGPL-3.0-only
"""NoxPlayer (夜神模拟器) detector.

Supports:
- Windows registry install path discovery (`BigNox`, `Uninstall\\Nox`)
- `bin\\nox_adb.exe` discovery
- Default port range `62001` and `62025..62035`
"""

from __future__ import annotations

from maacp.instance.emulators import (
    EmulatorDetectionBundle,
    RegistryReader,
    read_windows_registry_value,
    strip_windows_exe_path,
)
from maacp.util.platform import PlatformInfo, get_platform_info

NOX_PRIMARY_PORT = 62001
NOX_MULTI_START_PORT = 62025
NOX_MULTI_COUNT = 11

NOX_REGISTRY_KEYS: tuple[tuple[str, str, str], ...] = (
    ("HKLM", r"SOFTWARE\WOW6432Node\Microsoft\Windows\CurrentVersion\Uninstall\Nox", "DisplayIcon"),
    ("HKLM", r"SOFTWARE\Microsoft\Windows\CurrentVersion\Uninstall\Nox", "DisplayIcon"),
    ("HKLM", r"SOFTWARE\BigNox\VirtualBox", "InstallDir"),
)


def nox_default_ports() -> list[int]:
    """Return default NoxPlayer ADB ports (`62001`, `62025..62035`)."""
    return [NOX_PRIMARY_PORT, *(NOX_MULTI_START_PORT + i for i in range(NOX_MULTI_COUNT))]


def is_nox_port(port: int) -> bool:
    """Return True if `port` belongs to NoxPlayer's default ADB port range."""
    return port == NOX_PRIMARY_PORT or (
        NOX_MULTI_START_PORT <= port < NOX_MULTI_START_PORT + NOX_MULTI_COUNT
    )


def find_nox_install_dir(
    *,
    registry_reader: RegistryReader = read_windows_registry_value,
) -> str | None:
    """Locate NoxPlayer install directory from the Windows Registry."""
    for hive, subkey, value_name in NOX_REGISTRY_KEYS:
        raw = registry_reader(hive, subkey, value_name)
        if raw:
            resolved = strip_windows_exe_path(raw)
            if resolved.lower().endswith("\\bin") or resolved.lower().endswith("/bin"):
                resolved = resolved[:-4]
            if resolved:
                return resolved
    return None


def classify_nox_device(*, address: str, model: str | None, product: str | None) -> bool:
    """Return True if an ADB device entry matches NoxPlayer markers or port."""
    text = f"{model or ''} {product or ''}".lower()
    if any(marker in text for marker in ("nox", "bignox")):
        return True
    if ":" in address:
        host, port_s = address.rsplit(":", 1)
        if host in {"127.0.0.1", "localhost"} and port_s.isdigit():
            return is_nox_port(int(port_s))
    return False


async def detect_nox(
    *,
    platform_info: PlatformInfo | None = None,
    registry_reader: RegistryReader = read_windows_registry_value,
) -> EmulatorDetectionBundle:
    """Detect NoxPlayer on Windows and macOS."""
    plat = platform_info or get_platform_info()
    if not (plat.is_windows or plat.is_macos):
        return EmulatorDetectionBundle()

    adb_paths: list[str] = []
    if plat.is_windows:
        install_dir = find_nox_install_dir(registry_reader=registry_reader)
        if install_dir:
            sep = "\\" if "\\" in install_dir and "/" not in install_dir else "/"
            base = install_dir.rstrip("/\\")
            adb_paths.append(f"{base}{sep}bin{sep}nox_adb.exe")

    probe_targets = [("127.0.0.1", port, "Nox") for port in nox_default_ports()]
    return EmulatorDetectionBundle(
        candidates=[],
        adb_candidates=adb_paths,
        probe_targets=[(h, p, "Nox") for h, p, _ in probe_targets],
    )


__all__ = [
    "NOX_MULTI_COUNT",
    "NOX_MULTI_START_PORT",
    "NOX_PRIMARY_PORT",
    "NOX_REGISTRY_KEYS",
    "classify_nox_device",
    "detect_nox",
    "find_nox_install_dir",
    "is_nox_port",
    "nox_default_ports",
]
