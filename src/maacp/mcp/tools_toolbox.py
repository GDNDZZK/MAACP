# SPDX-License-Identifier: AGPL-3.0-only
"""Group E MCP tools: 8 toolbox tools (`copilot_validate`..`ref_read`).

Strictly aligned with MCP_SPEC.md §1, §7.1, and §8.
"""


from typing import Any, Literal

from fastmcp import FastMCP
from mcp.types import ToolAnnotations

from maacp.daemon.services import (
    BoxServiceProtocol,
    CopilotServiceProtocol,
    DepotServiceProtocol,
    GameDataServiceProtocol,
    InfraServiceProtocol,
    InstallerProtocol,
    Services,
)
from maacp.errors import ErrorCode, MaacpError
from maacp.mcp.descriptions import (
    DESC_BOX_QUERY,
    DESC_COPILOT_VALIDATE,
    DESC_DEPOT_EXPORT,
    DESC_INFRA_VALIDATE,
    DESC_ITEM_LOOKUP,
    DESC_MAA_UPDATE,
    DESC_REF_READ,
    DESC_STAGE_CATALOG,
)
from maacp.mcp.envelope import ok_envelope, tool_guard
from maacp.mcp.resources import read_uri_paginated

CopilotKind = Literal["copilot", "sss", "paradox"]
DepotFormat = Literal["arkplanner", "lolicon", "json", "csv"]
ExportOutput = Literal["inline", "file"]
ClientType = Literal[
    "Official",
    "Bilibili",
    "txwy",
    "YoStarEN",
    "YoStarJP",
    "YoStarKR",
]
UpdateComponent = Literal["core", "resource", "activity", "all"]
UpdateChannel = Literal["stable", "beta"]
UpdateSource = Literal["github", "mirrorchyan"]

_READONLY_LOCAL_ANNOTATIONS = ToolAnnotations(
    readOnlyHint=True,
    destructiveHint=False,
    idempotentHint=True,
    openWorldHint=False,
)


def _require_copilot(services: Services) -> CopilotServiceProtocol:
    svc = services.copilot
    if svc is None:
        raise MaacpError(ErrorCode.INTERNAL, "CopilotValidator service is not configured")
    return svc


def _require_infra(services: Services) -> InfraServiceProtocol:
    svc = services.infra
    if svc is None:
        raise MaacpError(ErrorCode.INTERNAL, "InfraValidator service is not configured")
    return svc


def _require_depot(services: Services) -> DepotServiceProtocol:
    svc = services.depot
    if svc is None:
        raise MaacpError(ErrorCode.INTERNAL, "DepotExporter service is not configured")
    return svc


def _require_box(services: Services) -> BoxServiceProtocol:
    svc = services.box
    if svc is None:
        raise MaacpError(ErrorCode.INTERNAL, "BoxService is not configured")
    return svc


def _require_gamedata(services: Services) -> GameDataServiceProtocol:
    svc = services.gamedata
    if svc is None:
        raise MaacpError(ErrorCode.INTERNAL, "GameDataService is not configured")
    return svc


def _require_installer(services: Services) -> InstallerProtocol:
    svc = services.installer
    if svc is None:
        raise MaacpError(ErrorCode.INTERNAL, "InstallManager service is not configured")
    return svc


def register_toolbox_tools(mcp: FastMCP, services: Services) -> None:
    """Register Group E (8 toolbox tools) on `mcp`."""

    @mcp.tool(
        name="copilot_validate",
        description=DESC_COPILOT_VALIDATE,
        annotations=_READONLY_LOCAL_ANNOTATIONS,
    )
    @tool_guard
    async def copilot_validate(
        copilot_ref: str | None = None,
        json: dict[str, Any] | str | None = None,
        path: str | None = None,
        kind: CopilotKind = "copilot",
    ) -> dict[str, Any]:
        svc = _require_copilot(services)
        result = await svc.validate(
            copilot_ref=copilot_ref,
            json_data=json,
            path=path,
            kind=kind,
        )
        return ok_envelope(result)

    @mcp.tool(
        name="infra_validate",
        description=DESC_INFRA_VALIDATE,
        annotations=_READONLY_LOCAL_ANNOTATIONS,
    )
    @tool_guard
    def infra_validate(
        json: dict[str, Any] | str | None = None,
        path: str | None = None,
        infra_ref: str | None = None,
    ) -> dict[str, Any]:
        svc = _require_infra(services)
        result = svc.validate(
            json_data=json,
            path=path,
            infra_ref=infra_ref,
        )
        return ok_envelope(result)

    @mcp.tool(
        name="depot_export",
        description=DESC_DEPOT_EXPORT,
        annotations=_READONLY_LOCAL_ANNOTATIONS,
    )
    @tool_guard
    def depot_export(
        depot_ref: str,
        format: DepotFormat,
        output: ExportOutput = "inline",
    ) -> dict[str, Any]:
        svc = _require_depot(services)
        result = svc.export(
            depot_ref,
            fmt=format,
            output=output,
        )
        return ok_envelope(result)

    @mcp.tool(
        name="box_query",
        description=DESC_BOX_QUERY,
        annotations=_READONLY_LOCAL_ANNOTATIONS,
    )
    @tool_guard
    def box_query(
        box_ref: str = "latest",
        names: list[str] | None = None,
        rarity: list[int] | None = None,
        min_elite: int | None = None,
        owned: bool | None = True,
        limit: int = 50,
        offset: int = 0,
    ) -> dict[str, Any]:
        svc = _require_box(services)
        result = svc.query(
            box_ref=box_ref,
            names=names,
            rarity=rarity,
            min_elite=min_elite,
            owned=owned,
            limit=limit,
            offset=offset,
        )
        return ok_envelope(result)

    @mcp.tool(
        name="stage_catalog",
        description=DESC_STAGE_CATALOG,
        annotations=_READONLY_LOCAL_ANNOTATIONS,
    )
    @tool_guard
    def stage_catalog(
        query: str | None = None,
        client_type: ClientType = "Official",
        open_today: bool = False,
        include_activity: bool = True,
        limit: int = 50,
    ) -> dict[str, Any]:
        svc = _require_gamedata(services)
        result = svc.stage_catalog(
            query=query,
            client_type=client_type,
            open_today=open_today,
            include_activity=include_activity,
            limit=limit,
        )
        return ok_envelope(result)

    @mcp.tool(
        name="item_lookup",
        description=DESC_ITEM_LOOKUP,
        annotations=_READONLY_LOCAL_ANNOTATIONS,
    )
    @tool_guard
    def item_lookup(
        query: str,
        limit: int = 20,
    ) -> dict[str, Any]:
        svc = _require_gamedata(services)
        result = svc.item_lookup(query, limit=limit)
        return ok_envelope(result)

    @mcp.tool(
        name="maa_update",
        description=DESC_MAA_UPDATE,
        annotations=ToolAnnotations(
            readOnlyHint=False,
            destructiveHint=False,
            idempotentHint=False,
            openWorldHint=True,
        ),
    )
    @tool_guard
    async def maa_update(
        component: UpdateComponent = "all",
        check_only: bool = True,
        channel: UpdateChannel | None = None,
        source: UpdateSource | None = None,
        restart_workers: bool = False,
    ) -> dict[str, Any]:
        svc = _require_installer(services)
        if check_only:
            result = await svc.check_updates(
                component=component,
                channel=channel,
                source=source,
            )
            return ok_envelope(result)
        if services.shutting_down:
            raise MaacpError(
                ErrorCode.DAEMON_SHUTTING_DOWN,
                "Daemon is shutting down; updates are rejected",
            )
        result = await svc.start_update(
            component=component,
            channel=channel,
            source=source,
            restart_workers=restart_workers,
        )
        return ok_envelope(result)

    @mcp.tool(
        name="ref_read",
        description=DESC_REF_READ,
        annotations=_READONLY_LOCAL_ANNOTATIONS,
    )
    @tool_guard
    async def ref_read(
        uri: str,
        offset: int = 0,
        limit: int = 50,
    ) -> dict[str, Any]:
        return await read_uri_paginated(
            services,
            uri,
            offset=offset,
            limit=limit,
        )


__all__ = ["register_toolbox_tools"]
