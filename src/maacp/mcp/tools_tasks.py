# SPDX-License-Identifier: AGPL-3.0-only
"""Group B MCP tools: `maa_task_schema` and `maa_run`.

Strictly aligned with MCP_SPEC.md §1 and §3.1–§3.2.
"""


from typing import Any, Literal

from fastmcp import Context, FastMCP
from mcp.types import ToolAnnotations

from maacp.daemon.services import RunManagerProtocol, Services
from maacp.errors import ErrorCode, MaacpError
from maacp.mcp.descriptions import DESC_MAA_RUN, DESC_MAA_TASK_SCHEMA
from maacp.mcp.envelope import ok_envelope, report_progress_safe, tool_guard
from maacp.tasks.base import TaskRegistryProtocol, TaskType

TaskTypeOrAll = Literal[
    "*",
    "StartUp",
    "CloseDown",
    "Fight",
    "Recruit",
    "Infrast",
    "Mall",
    "Award",
    "Roguelike",
    "Reclamation",
    "Copilot",
    "SSSCopilot",
    "ParadoxCopilot",
    "Depot",
    "OperBox",
    "Custom",
    "SingleStep",
    "VideoRecognition",
    "SwitchTheme",
    "OperProgress",
    "StrongholdProtocol",
]


def _require_task_registry(services: Services) -> TaskRegistryProtocol:
    registry = services.task_registry
    if registry is None:
        raise MaacpError(
            ErrorCode.INTERNAL,
            "TaskRegistry service is not configured",
        )
    return registry


def _require_run_manager(services: Services) -> RunManagerProtocol:
    mgr = services.run_manager
    if mgr is None:
        raise MaacpError(
            ErrorCode.INTERNAL,
            "RunManager service is not configured",
        )
    return mgr


def _resolve_core_version(services: Services) -> str | None:
    if services.installer is not None:
        status = services.installer.current_status()
        ver = status.get("version")
        if isinstance(ver, str) and ver.strip():
            return ver.strip()
    if services.instance_manager is not None:
        for info in services.instance_manager.list_instances():
            if info.core_version:
                return info.core_version
    return None


def register_task_tools(mcp: FastMCP, services: Services) -> None:
    """Register Group B (2 MAA task tools: `maa_task_schema`, `maa_run`) on `mcp`."""

    @mcp.tool(
        name="maa_task_schema",
        description=DESC_MAA_TASK_SCHEMA,
        annotations=ToolAnnotations(
            readOnlyHint=True,
            destructiveHint=False,
            idempotentHint=True,
            openWorldHint=False,
        ),
    )
    @tool_guard
    def maa_task_schema(type: TaskTypeOrAll) -> dict[str, Any]:
        registry = _require_task_registry(services)
        core_version = _resolve_core_version(services)
        if type == "*":
            return ok_envelope({"tasks": registry.list_index(), "core_version": core_version})
        spec = registry.get(type)
        return ok_envelope(
            {
                "type": spec.type,
                "core_version": core_version,
                "schema": spec.schema(),
                "runtime_mutable_fields": spec.runtime_mutable_fields,
                "immutable_fields": spec.immutable_fields,
                "maacp_extensions": spec.maacp_extensions,
                "examples": spec.examples(),
                "notes": spec.notes(),
            }
        )

    @mcp.tool(
        name="maa_run",
        description=DESC_MAA_RUN,
        annotations=ToolAnnotations(
            readOnlyHint=False,
            destructiveHint=False,
            idempotentHint=False,
            openWorldHint=False,
        ),
    )
    @tool_guard
    async def maa_run(
        instance_id: str,
        type: TaskType,
        params: dict[str, Any] | None = None,
        wait_s: float = 20.0,
        max_events: int = 50,
        ctx: Context | None = None,
    ) -> dict[str, Any]:
        if services.shutting_down:
            raise MaacpError(
                ErrorCode.DAEMON_SHUTTING_DOWN,
                "Daemon is shutting down; new task runs are rejected",
            )
        mgr = _require_run_manager(services)

        async def _progress_cb(event_count: int, message: str) -> None:
            await report_progress_safe(ctx, float(event_count), message=message)

        result = await mgr.start(
            instance_id,
            type,
            params if params is not None else {},
            wait_s=wait_s,
            max_events=max_events,
            progress_cb=_progress_cb if ctx is not None else None,
        )
        return ok_envelope(result)


__all__ = ["TaskTypeOrAll", "register_task_tools"]
