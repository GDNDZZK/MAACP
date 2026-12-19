# SPDX-License-Identifier: AGPL-3.0-only
"""Cross-platform device & emulator discovery (`device_discover`).

Strictly aligned with ARCHITECTURE.md §5.3 and MCP_SPEC.md §2.1:
- Parses `adb devices -l`
- Performs read-only local TCP port probing (NEVER executes `adb connect`)
- Aggregates all 8 emulator detectors (MuMu12, LDPlayer, BlueStacks, Nox, MEmu,
  Waydroid, Redroid, PlayCover)
- Reads installed MaaResource / MaaCore `resource/config.json` to list `available_configs`
  and suggest matching connection configs
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
from collections.abc import Awaitable, Callable, Mapping, Sequence
from pathlib import Path
from typing import Any

from maacp.config import Settings
from maacp.errors import ErrorCode, MaacpError
from maacp.instance.adb import AdbDeviceEntry, AdbHelper
from maacp.instance.emulators import (
    EmulatorCandidate,
    EmulatorDetectionBundle,
    EmulatorName,
    detect_all_emulators,
)
from maacp.instance.emulators.bluestacks import classify_bluestacks_device
from maacp.instance.emulators.ldplayer import classify_ldplayer_device
from maacp.instance.emulators.memu import classify_memu_device
from maacp.instance.emulators.mumu import classify_mumu_device
from maacp.instance.emulators.nox import classify_nox_device
from maacp.instance.emulators.playcover import classify_playcover_device
from maacp.instance.emulators.redroid import classify_redroid_device
from maacp.instance.emulators.waydroid import classify_waydroid_device
from maacp.paths import Paths
from maacp.util.platform import PlatformInfo, get_platform_info

_LOG = logging.getLogger("maacp.instance.discover")

DEFAULT_TCP_PROBE_TIMEOUT_S = 0.25
TcpProbeFn = Callable[[str, int, float], Awaitable[bool]]
EmulatorDetectorFn = Callable[..., Awaitable[EmulatorDetectionBundle]]


async def probe_tcp_port(
    host: str,
    port: int,
    timeout_s: float = DEFAULT_TCP_PROBE_TIMEOUT_S,
) -> bool:
    """Test whether a local TCP port accepts connections without running `adb connect`."""
    writer: asyncio.StreamWriter | None = None
    try:
        _, writer = await asyncio.wait_for(
            asyncio.open_connection(host, port),
            timeout=timeout_s,
        )
        return True
    except (OSError, TimeoutError):
        return False
    finally:
        if writer is not None:
            writer.close()
            with contextlib.suppress(OSError, TimeoutError):
                await asyncio.wait_for(writer.wait_closed(), timeout=0.2)


def parse_resource_config_names(data: Any) -> list[str]:
    """Extract available connection profile names from MaaResource `resource/config.json`.

    Supports both:
    - Nested `"connection"` / `"configs"` sections (`{"connection": {"General": {...}, ...}}`)
    - Top-level profile dicts (`{"General": {...}, "CompatMac": {...}}`)
    """
    if not isinstance(data, dict):
        return []

    section: dict[str, Any] = data
    for wrapper_key in ("connection", "configs"):
        nested = data.get(wrapper_key)
        if isinstance(nested, dict):
            section = nested
            break

    names: list[str] = []
    for key, value in section.items():
        if not isinstance(key, str) or not key or key.startswith(("_", "$")):
            continue
        if isinstance(value, dict):
            names.append(key)
    return names


def _resolve_installed_core_dir(paths: Paths) -> Path | None:
    """Return the active installed Core root directory, if present."""
    if paths.explicit_core_dir is not None and paths.explicit_core_dir.is_dir():
        return paths.explicit_core_dir
    if paths.core_current_json.is_file():
        try:
            current = json.loads(paths.core_current_json.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return None
        if isinstance(current, dict):
            rel = current.get("path")
            if isinstance(rel, str) and rel.strip():
                candidate = (paths.core_dir / rel).resolve()
                if candidate.is_dir():
                    return candidate
            tag = current.get("tag")
            if isinstance(tag, str) and tag.strip():
                candidate = paths.core_version_dir(tag)
                if candidate.is_dir():
                    return candidate
    return None


def _resolve_resource_overlay_dir(paths: Paths) -> Path | None:
    """Return the active MaaResource overlay directory, if present."""
    if paths.explicit_resource_dir is not None and paths.explicit_resource_dir.is_dir():
        return paths.explicit_resource_dir
    if paths.resource_overlay_current_json.is_file():
        try:
            current = json.loads(paths.resource_overlay_current_json.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return None
        if isinstance(current, dict):
            sha = current.get("sha")
            if isinstance(sha, str) and sha.strip():
                candidate = paths.resource_overlay_sha_dir(sha)
                if candidate.is_dir():
                    return candidate
    return None


def is_core_installed(paths: Paths) -> bool:
    """Return True if a MaaCore package directory is currently installed."""
    return _resolve_installed_core_dir(paths) is not None


def load_available_configs(paths: Paths) -> list[str]:
    """Read `resource/config.json` from installed MaaResource / MaaCore and return profile names."""
    candidate_files: list[Path] = []

    overlay_dir = _resolve_resource_overlay_dir(paths)
    if overlay_dir is not None:
        candidate_files.append(overlay_dir / "resource" / "config.json")
        candidate_files.append(overlay_dir / "config.json")

    core_dir = _resolve_installed_core_dir(paths)
    if core_dir is not None:
        candidate_files.append(core_dir / "resource" / "config.json")
        candidate_files.append(core_dir / "config.json")

    merged: list[str] = []
    seen: set[str] = set()
    for cfg_file in candidate_files:
        if not cfg_file.is_file():
            continue
        try:
            parsed = json.loads(cfg_file.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            _LOG.debug("Failed to parse %s: %s", cfg_file, exc)
            continue
        for name in parse_resource_config_names(parsed):
            if name not in seen:
                seen.add(name)
                merged.append(name)
    return merged


def select_suggested_config(
    emulator: str,
    available_configs: Sequence[str],
    *,
    platform_info: PlatformInfo,
    preferred: str | None = None,
) -> str:
    """Choose the best connection config name matching installed `resource/config.json`."""
    avail_set = set(available_configs)
    avail_lower = {c.lower(): c for c in available_configs}

    preferences: list[str] = []
    if preferred:
        preferences.append(preferred)

    if emulator == "PlayCover":
        preferences.extend(["CompatMac", "PlayCover", "General"])
    elif emulator == "Waydroid":
        preferences.extend(["CompatPOSIXShell", "General"])
    elif emulator == "MuMuEmulator12":
        preferences.extend(["General", "MuMuPlayer12", "MuMuEmulator12"])
    elif emulator == "LDPlayer":
        preferences.extend(["General", "LDPlayer"])
    elif emulator == "BlueStacks":
        preferences.extend(["General", "BlueStacks"])
    elif emulator == "Nox":
        preferences.extend(["General", "Nox"])
    elif emulator == "MEmu":
        preferences.extend(["General", "MEmu"])
    elif emulator == "Redroid":
        preferences.extend(["General", "CompatPOSIXShell"])
    else:
        if platform_info.is_macos:
            preferences.extend(["General", "CompatMac"])
        else:
            preferences.append("General")

    if not avail_set:
        return preferences[0] if preferences else "General"

    for pref in preferences:
        if pref in avail_set:
            return pref
        matched = avail_lower.get(pref.lower())
        if matched is not None:
            return matched

    if "General" in avail_set:
        return "General"
    return available_configs[0]


def select_suggested_touch_mode(
    emulator: str,
    candidate: EmulatorCandidate | None = None,
) -> str:
    """Choose default `touch_mode` for a discovered device."""
    if candidate is not None and candidate.suggested_touch_mode:
        return candidate.suggested_touch_mode
    if emulator == "PlayCover":
        return "MacPlayTools"
    return "maatouch"


def classify_adb_device(
    entry: AdbDeviceEntry,
    candidate_by_address: Mapping[str, EmulatorCandidate],
) -> tuple[str, EmulatorCandidate | None]:
    """Classify an `adb devices -l` entry into a canonical emulator name or `physical`/`unknown`."""
    if entry.address in candidate_by_address:
        cand = candidate_by_address[entry.address]
        return (cand.emulator, cand)

    kwargs = {"address": entry.address, "model": entry.model, "product": entry.product}
    if classify_mumu_device(**kwargs):
        return ("MuMuEmulator12", None)
    if classify_ldplayer_device(**kwargs):
        return ("LDPlayer", None)
    if classify_bluestacks_device(**kwargs):
        return ("BlueStacks", None)
    if classify_nox_device(**kwargs):
        return ("Nox", None)
    if classify_memu_device(**kwargs):
        return ("MEmu", None)
    if classify_waydroid_device(**kwargs):
        return ("Waydroid", None)
    if classify_redroid_device(**kwargs):
        return ("Redroid", None)
    if classify_playcover_device(**kwargs):
        return ("PlayCover", None)

    if entry.usb is not None or (
        ":" not in entry.address and not entry.address.startswith("emulator-")
    ):
        return ("physical", None)
    return ("unknown", None)


def _validate_extra_ports(extra_ports: Sequence[int] | None) -> list[int]:
    if not extra_ports:
        return []
    validated: list[int] = []
    for port in extra_ports:
        if isinstance(port, bool) or not isinstance(port, int) or not (1 <= port <= 65535):
            raise MaacpError(
                ErrorCode.SCHEMA_INVALID,
                f"Invalid port in extra_ports: {port!r}",
                details={"port": port, "min": 1, "max": 65535},
                hint="extra_ports 中的端口须为 1..65535 的整数",
            )
        if port not in validated:
            validated.append(port)
    return validated


def _build_suggested_dict(
    *,
    emulator: str,
    candidate: EmulatorCandidate | None,
    available_configs: Sequence[str],
    platform_info: PlatformInfo,
    include_emulator_extras: bool,
) -> dict[str, Any]:
    suggested: dict[str, Any] = {
        "config": select_suggested_config(
            emulator,
            available_configs,
            platform_info=platform_info,
            preferred=candidate.suggested_config if candidate is not None else None,
        ),
        "touch_mode": select_suggested_touch_mode(emulator, candidate),
    }
    if include_emulator_extras and candidate is not None and candidate.extras is not None:
        suggested["extras"] = candidate.extras
    return suggested


async def discover_devices(
    *,
    settings: Settings | None = None,
    paths: Paths | None = None,
    adb_path: str | None = None,
    extra_ports: Sequence[int] | None = None,
    include_emulator_extras: bool = True,
    tcp_probe_timeout_s: float = DEFAULT_TCP_PROBE_TIMEOUT_S,
    adb_helper: AdbHelper | None = None,
    tcp_probe_fn: TcpProbeFn = probe_tcp_port,
    emulator_detector_fn: EmulatorDetectorFn = detect_all_emulators,
    platform_info: PlatformInfo | None = None,
) -> dict[str, Any]:
    """Discover connected ADB devices and open local emulator ports (MCP_SPEC.md §2.1).

    Never calls `adb connect`; TCP port checks only test socket reachability.
    """
    plat = platform_info or get_platform_info()
    resolved_paths = paths or (settings.paths if settings is not None else Paths.resolve())
    validated_extra_ports = _validate_extra_ports(extra_ports)

    # 1. Detect emulators first so emulator-bundled ADB candidates participate in locate()
    emu_bundle = await emulator_detector_fn(platform_info=plat)

    # 2. Locate ADB (raises ADB_NOT_FOUND if unavailable)
    helper = adb_helper or AdbHelper(
        settings=settings,
        paths=resolved_paths,
        adb_path=adb_path,
        platform_info=plat,
    )
    adb_loc = helper.locate(
        adb_path=adb_path,
        emulator_candidates=emu_bundle.adb_candidates,
    )

    # 3. Query `adb version` and `adb devices -l` concurrently with TCP probes
    candidate_by_addr: dict[str, EmulatorCandidate] = {}
    for cand in emu_bundle.candidates:
        for addr in cand.all_addresses():
            candidate_by_addr.setdefault(addr, cand)

    probe_map: dict[tuple[str, int], EmulatorName | str] = {}
    for host, port, emu_name in emu_bundle.probe_targets:
        probe_map.setdefault((host, port), emu_name)
    for port in validated_extra_ports:
        probe_map.setdefault(("127.0.0.1", port), "unknown")

    probe_items = list(probe_map.items())

    async def _probe_one(host: str, port: int) -> bool:
        return await tcp_probe_fn(host, port, tcp_probe_timeout_s)

    async def _probe_all() -> list[bool]:
        if not probe_items:
            return []
        return list(await asyncio.gather(*(_probe_one(h, p) for (h, p), _ in probe_items)))

    adb_ver, adb_entries, probe_results = await asyncio.gather(
        helper.version(adb_path=adb_loc.path),
        helper.devices(adb_path=adb_loc.path),
        _probe_all(),
    )

    # 4. Read available configs from installed MaaResource / Core
    available_configs = load_available_configs(resolved_paths)
    core_ready = is_core_installed(resolved_paths)

    # 5. Merge `adb devices -l` entries with emulator metadata
    devices_out: list[dict[str, Any]] = []
    seen_addresses: set[str] = set()

    for entry in adb_entries:
        seen_addresses.add(entry.address)
        emulator, cand = classify_adb_device(entry, candidate_by_addr)
        if cand is not None:
            seen_addresses.update(cand.all_addresses())

        model = entry.model or (cand.name if cand is not None else None) or emulator
        devices_out.append(
            {
                "address": entry.address,
                "state": entry.state,
                "model": model,
                "emulator": emulator,
                "suggested": _build_suggested_dict(
                    emulator=emulator,
                    candidate=cand,
                    available_configs=available_configs,
                    platform_info=plat,
                    include_emulator_extras=include_emulator_extras,
                ),
            }
        )

    # 6. Append open TCP endpoints not already reported by `adb devices -l`
    for ((host, port), probe_emu), is_open in zip(probe_items, probe_results, strict=True):
        if not is_open:
            continue
        address = f"{host}:{port}"
        if address in seen_addresses:
            continue
        seen_addresses.add(address)

        cand = candidate_by_addr.get(address)
        if cand is not None:
            emulator = cand.emulator
            model = cand.name or emulator
        else:
            emulator = str(probe_emu)
            if emulator == "unknown":
                # Re-check port-based classifiers for extra_ports
                pseudo = AdbDeviceEntry(address=address, state="tcp_open")
                emulator, _ = classify_adb_device(pseudo, candidate_by_addr)
            model = emulator

        devices_out.append(
            {
                "address": address,
                "state": "tcp_open",
                "model": model,
                "emulator": emulator,
                "suggested": _build_suggested_dict(
                    emulator=emulator,
                    candidate=cand,
                    available_configs=available_configs,
                    platform_info=plat,
                    include_emulator_extras=include_emulator_extras,
                ),
            }
        )

    return {
        "ok": True,
        "adb": {
            "path": adb_loc.path,
            "version": adb_ver,
            "source": adb_loc.source,
        },
        "devices": devices_out,
        "available_configs": available_configs,
        "core_installed": core_ready,
    }


__all__ = [
    "DEFAULT_TCP_PROBE_TIMEOUT_S",
    "EmulatorDetectorFn",
    "TcpProbeFn",
    "classify_adb_device",
    "discover_devices",
    "is_core_installed",
    "load_available_configs",
    "parse_resource_config_names",
    "probe_tcp_port",
    "select_suggested_config",
    "select_suggested_touch_mode",
]
