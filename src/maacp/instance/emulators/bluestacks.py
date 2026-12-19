# SPDX-License-Identifier: AGPL-3.0-only
"""BlueStacks emulator detector and `bluestacks.conf` parser.

Supports:
- Windows registry (`HKLM\\SOFTWARE\\BlueStacks_nxt`) and `bluestacks.conf` parsing
- `HD-Adb.exe` / macOS `HD-Adb` discovery
- Default port range `5555, 5565, 5575, 5585, 5595`
"""

from __future__ import annotations

import re
from pathlib import Path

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

BLUESTACKS_DEFAULT_PORTS: tuple[int, ...] = (5555, 5565, 5575, 5585, 5595)

BLUESTACKS_REGISTRY_KEYS: tuple[tuple[str, str, str], ...] = (
    ("HKLM", r"SOFTWARE\BlueStacks_nxt", "InstallDir"),
    ("HKLM", r"SOFTWARE\BlueStacks_nxt_cn", "InstallDir"),
    ("HKLM", r"SOFTWARE\BlueStacks_bgp64", "InstallDir"),
)

BLUESTACKS_DATA_DIR_KEYS: tuple[tuple[str, str, str], ...] = (
    ("HKLM", r"SOFTWARE\BlueStacks_nxt", "UserDefinedDir"),
    ("HKLM", r"SOFTWARE\BlueStacks_nxt_cn", "UserDefinedDir"),
    ("HKLM", r"SOFTWARE\BlueStacks_nxt", "DataDir"),
)

_BST_ADB_PORT_RE = re.compile(
    r'^bst\.instance\.([^.=]+)\.status\.adb_port\s*=\s*"?(\d+)"?\s*$'
)
_BST_DISPLAY_NAME_RE = re.compile(
    r'^bst\.instance\.([^.=]+)\.display_name\s*=\s*"([^"]*)"\s*$'
)


def bluestacks_default_ports() -> list[int]:
    """Return default BlueStacks local ADB ports."""
    return list(BLUESTACKS_DEFAULT_PORTS)


def parse_bluestacks_conf(
    conf_text: str,
    *,
    install_dir: str | None = None,
) -> list[EmulatorCandidate]:
    """Parse `bluestacks.conf` to extract per-instance ADB ports and names."""
    ports_by_inst: dict[str, int] = {}
    names_by_inst: dict[str, str] = {}

    for raw_line in conf_text.splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        m_port = _BST_ADB_PORT_RE.match(line)
        if m_port:
            inst_key = m_port.group(1)
            port = int(m_port.group(2))
            if 1 <= port <= 65535:
                ports_by_inst[inst_key] = port
            continue
        m_name = _BST_DISPLAY_NAME_RE.match(line)
        if m_name:
            names_by_inst[m_name.group(1)] = m_name.group(2)

    adb_candidates: tuple[str, ...] = ()
    if install_dir:
        sep = "\\" if "\\" in install_dir and "/" not in install_dir else "/"
        base = install_dir.rstrip("/\\")
        adb_candidates = (f"{base}{sep}HD-Adb.exe",)

    candidates: list[EmulatorCandidate] = []
    for idx, (inst_key, port) in enumerate(ports_by_inst.items()):
        candidates.append(
            EmulatorCandidate(
                emulator="BlueStacks",
                address=f"127.0.0.1:{port}",
                port=port,
                name=names_by_inst.get(inst_key, inst_key),
                index=idx,
                install_dir=install_dir,
                adb_candidates=adb_candidates,
                suggested_config="General",
                suggested_touch_mode="maatouch",
            )
        )
    return candidates


def classify_bluestacks_device(*, address: str, model: str | None, product: str | None) -> bool:
    """Return True if an ADB device entry matches BlueStacks markers."""
    text = f"{model or ''} {product or ''}".lower()
    if any(marker in text for marker in ("bluestacks", "bst", "hd-player")):
        return True
    if ":" in address:
        host, port_s = address.rsplit(":", 1)
        if host in {"127.0.0.1", "localhost"} and port_s.isdigit():
            port = int(port_s)
            return port in (5565, 5575, 5585, 5595)
    return False


async def detect_bluestacks(
    *,
    platform_info: PlatformInfo | None = None,
    runner: CommandRunner = run_subprocess_text,
    registry_reader: RegistryReader = read_windows_registry_value,
) -> EmulatorDetectionBundle:
    """Detect BlueStacks instances on Windows and macOS."""
    del runner
    plat = platform_info or get_platform_info()
    if not (plat.is_windows or plat.is_macos):
        return EmulatorDetectionBundle()

    candidates: list[EmulatorCandidate] = []
    adb_paths: list[str] = []
    probe_targets: list[tuple[str, int, str]] = []

    if plat.is_windows:
        install_dir: str | None = None
        for hive, subkey, value_name in BLUESTACKS_REGISTRY_KEYS:
            raw = registry_reader(hive, subkey, value_name)
            if raw:
                install_dir = strip_windows_exe_path(raw)
                break
        if install_dir:
            sep = "\\" if "\\" in install_dir and "/" not in install_dir else "/"
            base = install_dir.rstrip("/\\")
            adb_paths.append(f"{base}{sep}HD-Adb.exe")

        data_dir: str | None = None
        for hive, subkey, value_name in BLUESTACKS_DATA_DIR_KEYS:
            raw = registry_reader(hive, subkey, value_name)
            if raw:
                data_dir = strip_windows_exe_path(raw)
                break
        if data_dir:
            conf_path = Path(data_dir) / "bluestacks.conf"
            if conf_path.is_file():
                try:
                    conf_text = conf_path.read_text(encoding="utf-8", errors="replace")
                    candidates.extend(parse_bluestacks_conf(conf_text, install_dir=install_dir))
                except OSError:
                    pass
    elif plat.is_macos:
        mac_adb = "/Applications/BlueStacks.app/Contents/MacOS/HD-Adb"
        if Path(mac_adb).is_file():
            adb_paths.append(mac_adb)

    for cand in candidates:
        if cand.port is not None:
            probe_targets.append(("127.0.0.1", cand.port, "BlueStacks"))
    for port in bluestacks_default_ports():
        probe_targets.append(("127.0.0.1", port, "BlueStacks"))

    return EmulatorDetectionBundle(
        candidates=candidates,
        adb_candidates=adb_paths,
        probe_targets=[(h, p, "BlueStacks") for h, p, _ in probe_targets],
    )


__all__ = [
    "BLUESTACKS_DATA_DIR_KEYS",
    "BLUESTACKS_DEFAULT_PORTS",
    "BLUESTACKS_REGISTRY_KEYS",
    "bluestacks_default_ports",
    "classify_bluestacks_device",
    "detect_bluestacks",
    "parse_bluestacks_conf",
]
