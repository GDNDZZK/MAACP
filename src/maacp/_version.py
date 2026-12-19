# SPDX-License-Identifier: AGPL-3.0-only
"""Version and project metadata constants for MAACP."""

from __future__ import annotations

__version__: str = "1.0.0"
PROJECT_NAME: str = "MAACP"
PROJECT_URL: str = "https://github.com/GDNDZZK/MAACP"
LICENSE_SPDX: str = "AGPL-3.0-only"


def build_user_agent(version: str = __version__) -> str:
    """Build the standard HTTP User-Agent string per ARCHITECTURE §8."""
    return f"{PROJECT_NAME}/{version} (+{PROJECT_URL})"


USER_AGENT: str = build_user_agent()

__all__ = [
    "LICENSE_SPDX",
    "PROJECT_NAME",
    "PROJECT_URL",
    "USER_AGENT",
    "__version__",
    "build_user_agent",
]
