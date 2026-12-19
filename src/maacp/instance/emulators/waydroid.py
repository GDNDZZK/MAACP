# SPDX-License-Identifier: AGPL-3.0-only
"""Waydroid (Linux Android container) detector and `waydroid status` parser."""

from __future__ import annotations

import ipaddress
import re
import shutil

from maacp.instance.emulators import (
    CommandRunner,
    EmulatorCandidate,
    EmulatorDetectionBundle,
    run_subprocess_text,
)
from maacp.util.platform import PlatformInfo, get_platform_info

WAYDROID_ADB_PORT = 5555
_KV_RE = re.compile(r"^([^:]+):\s*(.*)$")


def parse_waydroid_status(stdout: str) -> EmulatorCandidate | None:
    """Parse `waydroid status` output into an `EmulatorCandidate` when an IP is present.

    Example `waydroid status` output:
        Session:        RUNNING
        Container:      RUNNING
        Vendor type:    MAINLINE
        IP address:     192.168.240.112
        Session user:   user(1000)
    """
    fields: dict[str, str] = {}
    for raw_line in stdout.splitlines():
        line = raw_line.strip()
        if not line:
            continue
        match = _KV_RE.match(line)
        if match:
            fields[match.group(1).strip().lower()] = match.group(2).strip()

    ip_str = fields.get("ip address", "").strip()
    if not ip_str or ip_str.upper() in {"UNKNOWN", "NONE", "N/A"}:
        return None
    try:
        ipaddress.ip_address(ip_str)
    except ValueError:
        return None

    session_state = fields.get("session", "").upper()
    container_state = fields.get("container", "").upper()
    running = session_state == "RUNNING" or container_state == "RUNNING"

    return EmulatorCandidate(
        emulator="Waydroid",
        address=f"{ip_str}:{WAYDROID_ADB_PORT}",
        port=WAYDROID_ADB_PORT,
        name="Waydroid",
        suggested_config="CompatPOSIXShell",
        suggested_touch_mode="maatouch",
        running=running,
    )


def classify_waydroid_device(*, address: str, model: str | None, product: str | None) -> bool:
    """Return True if an ADB device entry matches Waydroid markers."""
    text = f"{model or ''} {product or ''}".lower()
    if "waydroid" in text:
        return True
    return address.startswith("192.168.240.") and address.endswith(f":{WAYDROID_ADB_PORT}")


async def detect_waydroid(
    *,
    platform_info: PlatformInfo | None = None,
    runner: CommandRunner = run_subprocess_text,
) -> EmulatorDetectionBundle:
    """Detect running Waydroid container via `waydroid status` on Linux."""
    plat = platform_info or get_platform_info()
    if not plat.is_linux:
        return EmulatorDetectionBundle()

    waydroid_bin = "waydroid"
    if runner is run_subprocess_text:
        found = shutil.which("waydroid")
        if not found:
            return EmulatorDetectionBundle()
        waydroid_bin = found

    rc, stdout, _ = await runner([waydroid_bin, "status"], 3.0)
    if rc != 0 or not stdout.strip():
        return EmulatorDetectionBundle()

    cand = parse_waydroid_status(stdout)
    if cand is None:
        return EmulatorDetectionBundle()

    host = cand.address.rsplit(":", 1)[0]
    return EmulatorDetectionBundle(
        candidates=[cand],
        adb_candidates=[],
        probe_targets=[(host, WAYDROID_ADB_PORT, "Waydroid")],
    )


__all__ = [
    "WAYDROID_ADB_PORT",
    "classify_waydroid_device",
    "detect_waydroid",
    "parse_waydroid_status",
]
