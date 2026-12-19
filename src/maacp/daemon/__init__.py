# SPDX-License-Identifier: AGPL-3.0-only
"""Daemon lifecycle, dependency injection container, and FastMCP app factory."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from maacp.daemon.services import Services

if TYPE_CHECKING:
    from maacp.daemon.app import build_app


def __getattr__(name: str) -> Any:
    if name == "build_app":
        from maacp.daemon.app import build_app

        return build_app
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


__all__ = ["Services", "build_app"]
