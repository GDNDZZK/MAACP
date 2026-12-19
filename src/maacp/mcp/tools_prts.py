# SPDX-License-Identifier: AGPL-3.0-only
"""Group D MCP tools: all 8 read-only prts.plus tools.

Strictly aligned with MCP_SPEC.md §1 and §6.7.
"""


from typing import Any, Literal

from fastmcp import FastMCP
from mcp.types import ToolAnnotations

from maacp.daemon.services import PrtsServiceProtocol, Services
from maacp.errors import ErrorCode, MaacpError
from maacp.mcp.descriptions import (
    DESC_PRTS_COMMENTS,
    DESC_PRTS_GET,
    DESC_PRTS_RECOMMENDATIONS,
    DESC_PRTS_SEARCH,
    DESC_PRTS_SET_GET,
    DESC_PRTS_SET_SEARCH,
    DESC_PRTS_STAGE_RESOLVE,
    DESC_PRTS_USER,
)
from maacp.mcp.envelope import ok_envelope, tool_guard

Difficulty = Literal["normal", "hard"]
CopilotOrderBy = Literal["hot", "id", "views"]
SetOrderBy = Literal["hot", "id"]
FitFilter = Literal["any", "full", "full_or_one_missing"]

_PRTS_ANNOTATIONS = ToolAnnotations(
    readOnlyHint=True,
    destructiveHint=False,
    idempotentHint=True,
    openWorldHint=True,
)


def _require_prts(services: Services) -> PrtsServiceProtocol:
    svc = services.prts
    if svc is None:
        raise MaacpError(
            ErrorCode.INTERNAL,
            "PrtsService is not configured",
        )
    return svc


def register_prts_tools(mcp: FastMCP, services: Services) -> None:
    """Register Group D (8 prts.plus read-only tools) on `mcp`."""

    @mcp.tool(
        name="prts_search",
        description=DESC_PRTS_SEARCH,
        annotations=_PRTS_ANNOTATIONS,
    )
    @tool_guard
    async def prts_search(
        stage: str | None = None,
        difficulty: Difficulty | None = None,
        keyword: str | None = None,
        operators: list[str] | None = None,
        exclude_operators: list[str] | None = None,
        uploader_id: str | None = None,
        order_by: CopilotOrderBy = "hot",
        page: int = 1,
        limit: int = 10,
        box_ref: str | None = None,
        fit_filter: FitFilter = "any",
        scan_limit: int = 50,
    ) -> dict[str, Any]:
        svc = _require_prts(services)
        result = await svc.search(
            stage=stage,
            difficulty=difficulty,
            keyword=keyword,
            operators=operators,
            exclude_operators=exclude_operators,
            uploader_id=uploader_id,
            order_by=order_by,
            page=page,
            limit=limit,
            box_ref=box_ref,
            fit_filter=fit_filter,
            scan_limit=scan_limit,
        )
        return ok_envelope(result)

    @mcp.tool(
        name="prts_get",
        description=DESC_PRTS_GET,
        annotations=_PRTS_ANNOTATIONS,
    )
    @tool_guard
    async def prts_get(
        code: str,
        include_actions: bool = False,
        box_ref: str | None = None,
    ) -> dict[str, Any]:
        svc = _require_prts(services)
        result = await svc.get(
            code,
            include_actions=include_actions,
            box_ref=box_ref,
        )
        return ok_envelope(result)

    @mcp.tool(
        name="prts_set_search",
        description=DESC_PRTS_SET_SEARCH,
        annotations=_PRTS_ANNOTATIONS,
    )
    @tool_guard
    async def prts_set_search(
        keyword: str | None = None,
        creator_id: str | None = None,
        order_by: SetOrderBy = "hot",
        page: int = 1,
        limit: int = 10,
    ) -> dict[str, Any]:
        svc = _require_prts(services)
        result = await svc.set_search(
            keyword=keyword,
            creator_id=creator_id,
            order_by=order_by,
            page=page,
            limit=limit,
        )
        return ok_envelope(result)

    @mcp.tool(
        name="prts_set_get",
        description=DESC_PRTS_SET_GET,
        annotations=_PRTS_ANNOTATIONS,
    )
    @tool_guard
    async def prts_set_get(
        code: str,
        resolve_members: bool = True,
        materialize: bool = False,
        box_ref: str | None = None,
    ) -> dict[str, Any]:
        svc = _require_prts(services)
        result = await svc.set_get(
            code,
            resolve_members=resolve_members,
            materialize=materialize,
            box_ref=box_ref,
        )
        return ok_envelope(result)

    @mcp.tool(
        name="prts_recommendations",
        description=DESC_PRTS_RECOMMENDATIONS,
        annotations=_PRTS_ANNOTATIONS,
    )
    @tool_guard
    async def prts_recommendations(
        operator: str | None = None,
        role: str | None = None,
        rarity: int | None = None,
        category: str | None = None,
        activity: str | None = None,
        stage: str | None = None,
        box_ref: str | None = None,
        limit: int = 10,
    ) -> dict[str, Any]:
        svc = _require_prts(services)
        result = await svc.recommendations(
            operator=operator,
            role=role,
            rarity=rarity,
            category=category,
            activity=activity,
            stage=stage,
            box_ref=box_ref,
            limit=limit,
        )
        return ok_envelope(result)

    @mcp.tool(
        name="prts_comments",
        description=DESC_PRTS_COMMENTS,
        annotations=_PRTS_ANNOTATIONS,
    )
    @tool_guard
    async def prts_comments(
        copilot_id: int | str,
        page: int = 1,
        limit: int = 20,
    ) -> dict[str, Any]:
        svc = _require_prts(services)
        result = await svc.comments(
            copilot_id,
            page=page,
            limit=limit,
        )
        return ok_envelope(result)

    @mcp.tool(
        name="prts_stage_resolve",
        description=DESC_PRTS_STAGE_RESOLVE,
        annotations=_PRTS_ANNOTATIONS,
    )
    @tool_guard
    async def prts_stage_resolve(
        query: str,
        difficulty: Difficulty | None = None,
        limit: int = 10,
    ) -> dict[str, Any]:
        svc = _require_prts(services)
        result = await svc.stage_resolve(
            query,
            difficulty=difficulty,
            limit=limit,
        )
        return ok_envelope(result)

    @mcp.tool(
        name="prts_user",
        description=DESC_PRTS_USER,
        annotations=_PRTS_ANNOTATIONS,
    )
    @tool_guard
    async def prts_user(
        user_id: str | None = None,
        user_name: str | None = None,
    ) -> dict[str, Any]:
        svc = _require_prts(services)
        result = await svc.user(
            user_id=user_id,
            user_name=user_name,
        )
        return ok_envelope(result)


__all__ = ["register_prts_tools"]
