# SPDX-License-Identifier: AGPL-3.0-only
"""Redroid (Docker Android container) detector.

Probes common local Redroid ports (`5555` and `5556..5560`) and classifies `redroid*`
ADB device models/products. Additional ports can be appended via `extra_ports`.
"""

from __future__ import annotations

from maacp.instance.emulators import EmulatorDetectionBundle
from maacp.util.platform import PlatformInfo, get_platform_info

REDROID_DEFAULT_PORTS: tuple[int, ...] = (5555, 5556, 5557, 5558, 5559, 5560)


def redroid_default_ports() -> list[int]:
    """Return common local Redroid ADB ports starting at 5555."""
    return list(REDROID_DEFAULT_PORTS)


def classify_redroid_device(*, address: str, model: str | None, product: str | None) -> bool:
    """Return True if an ADB device entry identifies itself as Redroid."""
    del address
    text = f"{model or ''} {product or ''}".lower()
    return "redroid" in text


async def detect_redroid(
    *,
    platform_info: PlatformInfo | None = None,
) -> EmulatorDetectionBundle:
    """Provide Redroid probe ports (primarily Linux, also reachable via Docker Desktop)."""
    plat = platform_info or get_platform_info()
    # On Linux probe 5555..5560; on Windows/macOS 5555 is already probed by other emulators
    ports = redroid_default_ports() if plat.is_linux else [5555]
    return EmulatorDetectionBundle(
        candidates=[],
        adb_candidates=[],
        probe_targets=[("127.0.0.1", port, "Redroid") for port in ports],
    )


__all__ = [
    "REDROID_DEFAULT_PORTS",
    "classify_redroid_device",
    "detect_redroid",
    "redroid_default_ports",
]
