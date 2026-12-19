# SPDX-License-Identifier: AGPL-3.0-only
"""Daemon lifecycle, dependency injection container, and FastMCP app factory."""

from __future__ import annotations

from maacp.daemon.app import build_app
from maacp.daemon.services import Services

__all__ = ["Services", "build_app"]
