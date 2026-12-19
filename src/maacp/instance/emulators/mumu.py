# SPDX-License-Identifier: AGPL-3.0-only
"""MuMu Player 12 / MuMu 6 / MuMu Pro emulator detector.

Supports:
- Windows registry install path discovery (`MuMuPlayer-12.0`, `MuMuPlayerGlobal-12.0`, etc.)
- `MuMuManager.exe info -v all` JSON output parsing (both single-instance and multi-instance dicts)
- `MuMuEmulator12` / `MumuExtras` connection extras generation (`{path, index, display: 0}`)
- Default port range `16384 + 32*n` (n=0..15) and MuMu6 `7555`
"""

from __future__ import annotations

import json
import logging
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

_LOG = logging.getLogger("maacp.instance.emulators.mumu")

MUMU12_BASE_PORT = 16384
MUMU12_PORT_STRIDE = 32
MUMU12_MAX_INSTANCES = 16
MUMU6_PORT = 7555

MUMU_REGISTRY_KEYS: tuple[tuple[str, str], ...] = (
    ("HKLM", r"SOFTWARE\WOW6432Node\Microsoft\Windows\CurrentVersion\Uninstall\MuMuPlayer-12.0"),
    ("HKLM", r"SOFTWARE\Microsoft\Windows\CurrentVersion\Uninstall\MuMuPlayer-12.0"),
    (
        "HKLM",
        r"SOFTWARE\WOW6432Node\Microsoft\Windows\CurrentVersion\Uninstall\MuMuPlayerGlobal-12.0",
    ),
    ("HKLM", r"SOFTWARE\Microsoft\Windows\CurrentVersion\Uninstall\MuMuPlayerGlobal-12.0"),
    ("HKLM", r"SOFTWARE\WOW6432Node\Microsoft\Windows\CurrentVersion\Uninstall\MuMuPlayer"),
    ("HKLM", r"SOFTWARE\Microsoft\Windows\CurrentVersion\Uninstall\MuMuPlayer"),
)


def mumu_default_ports() -> list[int]:
    """Return MuMu12 (`16384 + 32*n`, n=0..15) and MuMu6 (`7555`) local ADB ports."""
    ports = [MUMU12_BASE_PORT + MUMU12_PORT_STRIDE * i for i in range(MUMU12_MAX_INSTANCES)]
    ports.append(MUMU6_PORT)
    return ports


def is_mumu_port(port: int) -> bool:
    """Return True if `port` matches MuMu12 or MuMu6 default ADB ports."""
    if port == MUMU6_PORT:
        return True
    if port < MUMU12_BASE_PORT:
        return False
    offset = port - MUMU12_BASE_PORT
    return (
        offset % MUMU12_PORT_STRIDE == 0
        and (offset // MUMU12_PORT_STRIDE) < MUMU12_MAX_INSTANCES
    )


def build_mumu_extras(install_dir: str, index: int, *, display: int = 0) -> dict[str, Any]:
    """Build `AsstSetConnectionExtras` payload for MuMu12 (`MumuExtras`)."""
    return {
        "name": "MuMuEmulator12",
        "json": {
            "path": install_dir,
            "index": index,
            "display": display,
        },
    }


def _normalize_mumu_root(path_str: str) -> str:
    """Strip trailing `\\shell` or `\\nx_main` / `/shell` to get MuMu12 root install dir."""
    cleaned = strip_windows_exe_path(path_str)
    lower = cleaned.lower()
    for suffix in ("\\shell", "\\nx_main", "/shell", "/nx_main"):
        if lower.endswith(suffix):
            return cleaned[: -len(suffix)]
    return cleaned


def find_mumu_install_dir(
    *,
    registry_reader: RegistryReader = read_windows_registry_value,
) -> str | None:
    """Locate MuMu12 root installation directory from the Windows Registry."""
    for hive, subkey in MUMU_REGISTRY_KEYS:
        for value_name in ("InstallLocation", "DisplayIcon", "UninstallString"):
            raw = registry_reader(hive, subkey, value_name)
            if raw:
                root = _normalize_mumu_root(raw)
                if root:
                    return root
    return None


def mumu_adb_candidates(install_dir: str) -> list[str]:
    """Return possible `adb.exe` paths inside a MuMu12 install directory."""
    sep = "\\" if "\\" in install_dir and "/" not in install_dir else "/"
    base = install_dir.rstrip("/\\")
    return [
        f"{base}{sep}shell{sep}adb.exe",
        f"{base}{sep}nx_main{sep}adb.exe",
    ]


def mumu_manager_candidates(install_dir: str) -> list[str]:
    """Return possible `MuMuManager.exe` paths inside a MuMu12 install directory."""
    sep = "\\" if "\\" in install_dir and "/" not in install_dir else "/"
    base = install_dir.rstrip("/\\")
    return [
        f"{base}{sep}shell{sep}MuMuManager.exe",
        f"{base}{sep}nx_main{sep}MuMuManager.exe",
    ]


def parse_mumu_manager_info(
    raw_json: str,
    *,
    install_dir: str,
) -> list[EmulatorCandidate]:
    """Parse `MuMuManager.exe info -v all` JSON output into `EmulatorCandidate` objects.

    Handles both:
    - Single-instance object: `{"index": 0, "adb_host_ip": "127.0.0.1", "adb_port": 16384, ...}`
    - Multi-instance map: `{"0": {...}, "1": {...}}`
    """
    text = raw_json.strip()
    if not text:
        return []
    try:
        payload = json.loads(text)
    except json.JSONDecodeError as exc:
        _LOG.debug("Invalid MuMuManager JSON: %s", exc)
        return []

    if not isinstance(payload, dict):
        return []

    records: list[dict[str, Any]] = []
    if "index" in payload or "adb_port" in payload:
        records.append(payload)
    else:
        for key, value in payload.items():
            if isinstance(value, dict):
                rec = dict(value)
                if "index" not in rec and str(key).isdigit():
                    rec["index"] = int(key)
                records.append(rec)

    adb_paths = tuple(mumu_adb_candidates(install_dir))
    candidates: list[EmulatorCandidate] = []
    for rec in records:
        raw_index = rec.get("index", 0)
        try:
            index = int(raw_index)
        except (TypeError, ValueError):
            index = 0

        raw_port = rec.get("adb_port")
        port: int
        if isinstance(raw_port, int) and raw_port > 0:
            port = raw_port
        elif isinstance(raw_port, str) and raw_port.isdigit() and int(raw_port) > 0:
            port = int(raw_port)
        else:
            port = MUMU12_BASE_PORT + MUMU12_PORT_STRIDE * index

        host = str(rec.get("adb_host_ip") or "127.0.0.1").strip() or "127.0.0.1"
        name = str(rec.get("name")).strip() if rec.get("name") else None
        is_started = rec.get("is_android_started")
        if isinstance(is_started, bool):
            running: bool | None = is_started
        elif rec.get("player_state") is not None:
            running = str(rec.get("player_state")).lower() in {"start_finished", "running"}
        else:
            running = None

        candidates.append(
            EmulatorCandidate(
                emulator="MuMuEmulator12",
                address=f"{host}:{port}",
                port=port,
                name=name,
                index=index,
                install_dir=install_dir,
                adb_candidates=adb_paths,
                suggested_config="General",
                suggested_touch_mode="maatouch",
                extras=build_mumu_extras(install_dir, index, display=0),
                running=running,
            )
        )

    return candidates


def classify_mumu_device(*, address: str, model: str | None, product: str | None) -> bool:
    """Return True if an ADB device entry looks like a MuMu emulator."""
    text = f"{model or ''} {product or ''}".lower()
    if any(marker in text for marker in ("mumu", "nemu", "netease")):
        return True
    if ":" in address:
        host, port_s = address.rsplit(":", 1)
        if host in {"127.0.0.1", "localhost"} and port_s.isdigit():
            return is_mumu_port(int(port_s))
    return False


async def detect_mumu(
    *,
    platform_info: PlatformInfo | None = None,
    runner: CommandRunner = run_subprocess_text,
    registry_reader: RegistryReader = read_windows_registry_value,
) -> EmulatorDetectionBundle:
    """Detect MuMu12 / MuMu6 / MuMu Pro instances and probe ports."""
    plat = platform_info or get_platform_info()
    candidates: list[EmulatorCandidate] = []
    adb_paths: list[str] = []
    probe_targets: list[tuple[str, int, str]] = []

    if plat.is_windows:
        install_dir = find_mumu_install_dir(registry_reader=registry_reader)
        if install_dir:
            adb_paths.extend(mumu_adb_candidates(install_dir))
            mgr_exe = next(
                (p for p in mumu_manager_candidates(install_dir) if Path(p).is_file()),
                mumu_manager_candidates(install_dir)[0],
            )
            rc, stdout, _ = await runner([mgr_exe, "info", "-v", "all"], 5.0)
            if rc == 0 and stdout.strip():
                candidates.extend(parse_mumu_manager_info(stdout, install_dir=install_dir))

        for port in mumu_default_ports():
            probe_targets.append(("127.0.0.1", port, "MuMuEmulator12"))
    elif plat.is_macos:
        mac_adb = "/Applications/MuMuPlayer.app/Contents/MacOS/tools/adb"
        if Path(mac_adb).is_file():
            adb_paths.append(mac_adb)
        for port in mumu_default_ports():
            probe_targets.append(("127.0.0.1", port, "MuMuEmulator12"))

    for cand in candidates:
        if cand.port is not None:
            host = cand.address.rsplit(":", 1)[0] if ":" in cand.address else "127.0.0.1"
            probe_targets.append((host, cand.port, "MuMuEmulator12"))

    return EmulatorDetectionBundle(
        candidates=candidates,
        adb_candidates=adb_paths,
        probe_targets=[(h, p, "MuMuEmulator12") for h, p, _ in probe_targets],
    )


__all__ = [
    "MUMU6_PORT",
    "MUMU12_BASE_PORT",
    "MUMU12_MAX_INSTANCES",
    "MUMU12_PORT_STRIDE",
    "MUMU_REGISTRY_KEYS",
    "build_mumu_extras",
    "classify_mumu_device",
    "detect_mumu",
    "find_mumu_install_dir",
    "is_mumu_port",
    "mumu_adb_candidates",
    "mumu_default_ports",
    "mumu_manager_candidates",
    "parse_mumu_manager_info",
]
