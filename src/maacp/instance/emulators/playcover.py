# SPDX-License-Identifier: AGPL-3.0-only
"""macOS PlayCover detector (`127.0.0.1:1717`, `MacPlayTools`, `CompatMac`)."""

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path

from maacp.instance.emulators import EmulatorCandidate, EmulatorDetectionBundle
from maacp.util.platform import PlatformInfo, get_platform_info

PLAYCOVER_HOST = "127.0.0.1"
PLAYCOVER_PORT = 1717
PLAYCOVER_ADDRESS = f"{PLAYCOVER_HOST}:{PLAYCOVER_PORT}"

PLAYCOVER_APP_PATHS: tuple[Path, ...] = (
    Path("/Applications/PlayCover.app"),
    Path.home() / "Applications" / "PlayCover.app",
)


def is_playcover_port(port: int) -> bool:
    """Return True if `port` is the PlayCover MacPlayTools port (`1717`)."""
    return port == PLAYCOVER_PORT


def classify_playcover_device(*, address: str, model: str | None, product: str | None) -> bool:
    """Return True if an ADB device entry matches PlayCover / MacPlayTools."""
    text = f"{model or ''} {product or ''}".lower()
    if any(marker in text for marker in ("playcover", "macplaytools")):
        return True
    if ":" in address:
        host, port_s = address.rsplit(":", 1)
        if host in {"127.0.0.1", "localhost"} and port_s.isdigit():
            return int(port_s) == PLAYCOVER_PORT
    return False


def build_playcover_candidate() -> EmulatorCandidate:
    """Build the canonical macOS PlayCover candidate (`CompatMac` + `MacPlayTools`)."""
    return EmulatorCandidate(
        emulator="PlayCover",
        address=PLAYCOVER_ADDRESS,
        port=PLAYCOVER_PORT,
        name="PlayCover",
        suggested_config="CompatMac",
        suggested_touch_mode="MacPlayTools",
    )


async def detect_playcover(
    *,
    platform_info: PlatformInfo | None = None,
    path_exists_fn: Callable[[Path], bool] | None = None,
) -> EmulatorDetectionBundle:
    """Detect PlayCover on macOS (`127.0.0.1:1717`, `MacPlayTools`, `CompatMac`)."""
    plat = platform_info or get_platform_info()
    if not plat.is_macos:
        return EmulatorDetectionBundle()

    exists_fn = path_exists_fn or (lambda p: p.exists())
    app_installed = any(exists_fn(p) for p in PLAYCOVER_APP_PATHS)
    candidates = [build_playcover_candidate()] if app_installed else []
    return EmulatorDetectionBundle(
        candidates=candidates,
        adb_candidates=[],
        probe_targets=[(PLAYCOVER_HOST, PLAYCOVER_PORT, "PlayCover")],
    )


__all__ = [
    "PLAYCOVER_ADDRESS",
    "PLAYCOVER_APP_PATHS",
    "PLAYCOVER_HOST",
    "PLAYCOVER_PORT",
    "build_playcover_candidate",
    "classify_playcover_device",
    "detect_playcover",
    "is_playcover_port",
]
