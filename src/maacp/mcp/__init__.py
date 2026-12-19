# SPDX-License-Identifier: AGPL-3.0-only
"""MCP server registration and response envelope package."""

from __future__ import annotations

from maacp.mcp.envelope import (
    MaacpToolResult,
    build_device_control_result,
    error_envelope,
    ok_envelope,
    report_progress_safe,
    to_tool_error,
    tool_guard,
)

__all__ = [
    "MaacpToolResult",
    "build_device_control_result",
    "error_envelope",
    "ok_envelope",
    "report_progress_safe",
    "to_tool_error",
    "tool_guard",
]
