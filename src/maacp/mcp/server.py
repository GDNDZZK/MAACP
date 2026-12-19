# SPDX-License-Identifier: AGPL-3.0-only
"""MCP Server registration entrypoint (`register_mcp`).

Registers all 26 MCP tools across Groups A–E and all MCP Resources from MCP_SPEC.md §1 & §9.
"""

from __future__ import annotations

from fastmcp import FastMCP

from maacp.daemon.services import Services
from maacp.mcp.resources import register_resources
from maacp.mcp.tools_instance import register_instance_tools
from maacp.mcp.tools_prts import register_prts_tools
from maacp.mcp.tools_runs import register_run_tools
from maacp.mcp.tools_tasks import register_task_tools
from maacp.mcp.tools_toolbox import register_toolbox_tools
from maacp.tasks.policy import SERVER_INSTRUCTIONS


def register_mcp(mcp: FastMCP, services: Services) -> FastMCP:
    """Register all 26 MAACP MCP tools and all MCP resources onto `mcp`."""
    if not mcp.instructions:
        mcp.instructions = SERVER_INSTRUCTIONS

    register_instance_tools(mcp, services)  # Group A: 5 tools
    register_task_tools(mcp, services)  # Group B: 2 tools
    register_run_tools(mcp, services)  # Group C: 3 tools
    register_prts_tools(mcp, services)  # Group D: 8 tools
    register_toolbox_tools(mcp, services)  # Group E: 8 tools
    register_resources(mcp, services)  # All §9 Resources & templates
    return mcp


__all__ = ["register_mcp"]
