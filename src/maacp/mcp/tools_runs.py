# SPDX-License-Identifier: AGPL-3.0-only
"""Group C MCP tools: `run_wait`, `run_stop`, and `run_update_params`.

Strictly aligned with MCP_SPEC.md §1 and §4.1–§4.3.
"""


from typing import Any

from fastmcp import Context, FastMCP
from mcp.types import ToolAnnotations

from maacp.daemon.services import RunManagerProtocol, Services
from maacp.errors import ErrorCode, MaacpError
from maacp.mcp.descriptions import (
    DESC_RUN_STOP,
    DESC_RUN_UPDATE_PARAMS,
    DESC_RUN_WAIT,
)
from maacp.mcp.envelope import ok_envelope, report_progress_safe, tool_guard


def _require_run_manager(services: Services) -> RunManagerProtocol:
    mgr = services.run_manager
    if mgr is None:
        raise MaacpError(
            ErrorCode.INTERNAL,
            "RunManager service is not configured",
        )
    return mgr


def register_run_tools(mcp: FastMCP, services: Services) -> None:
    """Register Group C (3 run control tools) on `mcp`."""

    @mcp.tool(
        name="run_wait",
        description=DESC_RUN_WAIT,
        annotations=ToolAnnotations(
            readOnlyHint=True,
            destructiveHint=False,
            idempotentHint=True,
            openWorldHint=False,
        ),
    )
    @tool_guard
    async def run_wait(
        run_id: str,
        timeout_s: float = 30.0,
        since_seq: int = 0,
        max_events: int = 50,
        return_on_event: bool = False,
        include_raw: bool = False,
        ctx: Context | None = None,
    ) -> dict[str, Any]:
        mgr = _require_run_manager(services)

        async def _progress_cb(event_count: int, message: str) -> None:
            await report_progress_safe(ctx, float(event_count), message=message)

        result = await mgr.wait(
            run_id,
            timeout_s=timeout_s,
            since_seq=since_seq,
            max_events=max_events,
            return_on_event=return_on_event,
            include_raw=include_raw,
            progress_cb=_progress_cb if ctx is not None else None,
        )
        return ok_envelope(result)

    @mcp.tool(
        name="run_stop",
        description=DESC_RUN_STOP,
        annotations=ToolAnnotations(
            readOnlyHint=False,
            destructiveHint=False,
            idempotentHint=False,
            openWorldHint=False,
        ),
    )
    @tool_guard
    async def run_stop(
        run_id: str,
        timeout_s: float = 15.0,
    ) -> dict[str, Any]:
        mgr = _require_run_manager(services)
        result = await mgr.stop(run_id, timeout_s=timeout_s)
        return ok_envelope(result)

    @mcp.tool(
        name="run_update_params",
        description=DESC_RUN_UPDATE_PARAMS,
        annotations=ToolAnnotations(
            readOnlyHint=False,
            destructiveHint=False,
            idempotentHint=False,
            openWorldHint=False,
        ),
    )
    @tool_guard
    async def run_update_params(
        run_id: str,
        patch: dict[str, Any],
    ) -> dict[str, Any]:
        if services.shutting_down:
            raise MaacpError(
                ErrorCode.DAEMON_SHUTTING_DOWN,
                "Daemon is shutting down; parameter updates are rejected",
            )
        mgr = _require_run_manager(services)
        result = await mgr.update_params(run_id, patch)
        return ok_envelope(result)


__all__ = ["register_run_tools"]
