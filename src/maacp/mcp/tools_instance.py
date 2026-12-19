# SPDX-License-Identifier: AGPL-3.0-only
"""Group A MCP tools: device discovery, instance lifecycle, and device_control fallback.

Strictly aligned with MCP_SPEC.md §1 and §2.1–§2.5.
"""


from typing import Any, Literal

from fastmcp import FastMCP
from mcp.types import ToolAnnotations

from maacp.daemon.services import InstanceManagerProtocol, Services
from maacp.errors import ErrorCode, MaacpError
from maacp.mcp.descriptions import (
    DESC_DEVICE_CONTROL,
    DESC_DEVICE_DISCOVER,
    DESC_INSTANCE_CONNECT,
    DESC_INSTANCE_DISCONNECT,
    DESC_INSTANCE_STATUS,
)
from maacp.mcp.envelope import (
    MaacpToolResult,
    build_device_control_result,
    ok_envelope,
    tool_guard,
)

TouchMode = Literal[
    "minitouch",
    "maatouch",
    "adb",
    "MacPlayTools",
    "MaaFwAdb",
    "MumuExtras",
]
ClientType = Literal[
    "Official",
    "Bilibili",
    "txwy",
    "YoStarEN",
    "YoStarJP",
    "YoStarKR",
]
CoordSpace = Literal["screenshot", "core", "device"]
ImageFormat = Literal["jpeg", "png"]

MAX_DEVICE_CONTROL_IMAGES = 4


def _require_instance_manager(services: Services) -> InstanceManagerProtocol:
    mgr = services.instance_manager
    if mgr is None:
        raise MaacpError(
            ErrorCode.INTERNAL,
            "InstanceManager service is not configured",
        )
    return mgr


def _ensure_accepting_writes(services: Services) -> None:
    if services.shutting_down:
        raise MaacpError(
            ErrorCode.DAEMON_SHUTTING_DOWN,
            "Daemon is shutting down; new operations are rejected",
        )


def register_instance_tools(mcp: FastMCP, services: Services) -> None:
    """Register Group A (5 device & instance tools) on `mcp`."""

    @mcp.tool(
        name="device_discover",
        description=DESC_DEVICE_DISCOVER,
        annotations=ToolAnnotations(
            readOnlyHint=True,
            destructiveHint=False,
            idempotentHint=True,
            openWorldHint=False,
        ),
    )
    @tool_guard
    async def device_discover(
        adb_path: str | None = None,
        extra_ports: list[int] | None = None,
        include_emulator_extras: bool = True,
    ) -> dict[str, Any]:
        mgr = _require_instance_manager(services)
        result = await mgr.discover(
            adb_path=adb_path,
            extra_ports=extra_ports,
            include_emulator_extras=include_emulator_extras,
        )
        return ok_envelope(result)

    @mcp.tool(
        name="instance_connect",
        description=DESC_INSTANCE_CONNECT,
        annotations=ToolAnnotations(
            readOnlyHint=False,
            destructiveHint=False,
            idempotentHint=True,
            openWorldHint=False,
        ),
    )
    @tool_guard
    async def instance_connect(
        address: str,
        instance_id: str | None = None,
        adb_path: str | None = None,
        config: str | None = None,
        touch_mode: TouchMode | None = None,
        client_type: ClientType | None = None,
        extras: dict[str, Any] | None = None,
        deployment_with_pause: bool | None = None,
        adb_lite: bool | None = None,
        kill_adb_on_exit: bool | None = None,
        auto_reconnect: bool = True,
        timeout_s: float = 50.0,
    ) -> dict[str, Any]:
        _ensure_accepting_writes(services)
        mgr = _require_instance_manager(services)
        result = await mgr.connect(
            address=address,
            instance_id=instance_id,
            adb_path=adb_path,
            config=config,
            touch_mode=touch_mode,
            client_type=client_type,
            extras=extras,
            deployment_with_pause=deployment_with_pause,
            adb_lite=adb_lite,
            kill_adb_on_exit=kill_adb_on_exit,
            auto_reconnect=auto_reconnect,
            timeout_s=timeout_s,
        )
        return ok_envelope(result)

    @mcp.tool(
        name="instance_disconnect",
        description=DESC_INSTANCE_DISCONNECT,
        annotations=ToolAnnotations(
            readOnlyHint=False,
            destructiveHint=False,
            idempotentHint=True,
            openWorldHint=False,
        ),
    )
    @tool_guard
    async def instance_disconnect(
        instance_id: str,
        force: bool = False,
        forget: bool = False,
    ) -> dict[str, Any]:
        mgr = _require_instance_manager(services)
        result = await mgr.disconnect(
            instance_id,
            force=force,
            forget=forget,
        )
        return ok_envelope(result)

    @mcp.tool(
        name="instance_status",
        description=DESC_INSTANCE_STATUS,
        annotations=ToolAnnotations(
            readOnlyHint=True,
            destructiveHint=False,
            idempotentHint=True,
            openWorldHint=False,
        ),
    )
    @tool_guard
    async def instance_status(
        instance_id: str | None = None,
    ) -> dict[str, Any]:
        mgr = _require_instance_manager(services)
        result = await mgr.status(instance_id=instance_id)
        return ok_envelope(result)

    @mcp.tool(
        name="device_control",
        description=DESC_DEVICE_CONTROL,
        annotations=ToolAnnotations(
            readOnlyHint=False,
            destructiveHint=False,
            idempotentHint=False,
            openWorldHint=False,
        ),
    )
    @tool_guard
    async def device_control(
        instance_id: str,
        commands: str,
        coord_space: CoordSpace = "screenshot",
        screenshot_after: bool = False,
        max_side: int | None = None,
        image_format: ImageFormat = "jpeg",
    ) -> MaacpToolResult:
        _ensure_accepting_writes(services)
        mgr = _require_instance_manager(services)
        raw = await mgr.device_control(
            instance_id,
            commands,
            coord_space=coord_space,
            screenshot_after=screenshot_after,
            max_side=max_side,
            image_format=image_format,
        )
        log_lines_raw = raw.get("log_lines")
        log_lines = [str(line) for line in log_lines_raw] if isinstance(log_lines_raw, list) else []

        images_raw = raw.get("images")
        images: list[tuple[bytes, str]] = []
        if isinstance(images_raw, list):
            for entry in images_raw[:MAX_DEVICE_CONTROL_IMAGES]:
                if (
                    isinstance(entry, tuple)
                    and len(entry) == 2
                    and isinstance(entry[0], (bytes, bytearray))
                    and isinstance(entry[1], str)
                ):
                    images.append((bytes(entry[0]), entry[1]))

        raw_payload = raw.get("payload")
        if isinstance(raw_payload, dict):
            payload = dict(raw_payload)
        else:
            payload = {
                k: v
                for k, v in raw.items()
                if k not in {"log_lines", "images", "payload", "result"}
            }
            payload.setdefault("ok", True)

        is_error = not bool(payload.get("ok", True))
        return build_device_control_result(
            log_lines,
            payload,
            images=images,
            is_error=is_error,
        )


__all__ = ["register_instance_tools"]
