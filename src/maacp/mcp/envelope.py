# SPDX-License-Identifier: AGPL-3.0-only
"""MCP response envelope helpers, MaacpError -> ToolError mapping, and progress helpers.

Strictly aligned with MCP_SPEC.md §0.1 and §0.2.
Verified against fastmcp 2.14.7.
"""

from __future__ import annotations

import base64
import functools
import inspect
import json
import logging
from collections.abc import Awaitable, Callable, Mapping, Sequence
from typing import Any, ParamSpec, TypeVar

from fastmcp import Context
from fastmcp.exceptions import ToolError
from fastmcp.tools.tool import ToolResult
from mcp.types import CallToolResult, ContentBlock, ImageContent, TextContent

from maacp.errors import ErrorCode, MaacpError, WarningDict
from maacp.util.ulid import new_prefixed_id

_LOG = logging.getLogger("maacp.mcp")

P = ParamSpec("P")
R = TypeVar("R")


def ok_envelope(
    data: Mapping[str, Any] | None = None,
    *,
    warnings: Sequence[WarningDict] | None = None,
    **extra: Any,
) -> dict[str, Any]:
    """Build a canonical success payload `{"ok": true, ...}`."""
    result: dict[str, Any] = {"ok": True}
    if data:
        result.update(data)
    if extra:
        result.update(extra)
    if warnings is not None:
        result["warnings"] = list(warnings)
    return result


def error_envelope(err: MaacpError) -> dict[str, Any]:
    """Build a canonical failure payload `{"ok": false, "error": {...}}`."""
    return err.to_envelope()


def to_tool_error(
    exc: BaseException,
    *,
    logger: logging.Logger | None = None,
) -> ToolError:
    """Convert any exception into a FastMCP `ToolError` carrying canonical error JSON."""
    if isinstance(exc, ToolError):
        return exc

    if isinstance(exc, MaacpError):
        return ToolError(json.dumps(exc.to_envelope(), ensure_ascii=False))

    trace_id = new_prefixed_id("trc_")
    (logger or _LOG).exception("Unhandled exception in MCP tool (trace_id=%s)", trace_id)
    internal = MaacpError(
        ErrorCode.INTERNAL,
        f"Unexpected internal error: {type(exc).__name__}",
        details={"trace_id": trace_id},
        hint="查看 daemon 日志中对应 trace_id 获取详细堆栈",
    )
    return ToolError(json.dumps(internal.to_envelope(), ensure_ascii=False))


class MaacpToolResult(ToolResult):
    """ToolResult subclass supporting `isError=True` with multi-content responses.

    Used by `device_control` (MCP_SPEC.md §2.5) when a batch partially fails yet
    must still return executed log lines, JSON metadata, and captured images.
    """

    def __init__(
        self,
        content: list[ContentBlock] | Any | None = None,
        structured_content: dict[str, Any] | Any | None = None,
        meta: dict[str, Any] | None = None,
        *,
        is_error: bool = False,
    ) -> None:
        super().__init__(content=content, structured_content=structured_content, meta=meta)
        self.is_error = is_error

    def to_mcp_result(
        self,
    ) -> list[ContentBlock] | tuple[list[ContentBlock], dict[str, Any]] | CallToolResult:
        if self.is_error:
            return CallToolResult(
                content=self.content,
                structuredContent=self.structured_content,
                isError=True,
                _meta=self.meta,
            )
        return super().to_mcp_result()


def build_device_control_result(
    log_lines: Sequence[str],
    payload: dict[str, Any],
    *,
    images: Sequence[tuple[bytes, str]] = (),
    is_error: bool = False,
) -> MaacpToolResult:
    """Assemble `device_control` output: TextContent(log) + TextContent(JSON) + ImageContent*n."""
    blocks: list[ContentBlock] = [
        TextContent(type="text", text="\n".join(log_lines)),
        TextContent(type="text", text=json.dumps(payload, ensure_ascii=False)),
    ]
    for raw_bytes, mime_type in images:
        blocks.append(
            ImageContent(
                type="image",
                data=base64.b64encode(raw_bytes).decode("ascii"),
                mimeType=mime_type,
            )
        )
    return MaacpToolResult(content=blocks, structured_content=None, is_error=is_error)


def tool_guard(
    fn: Callable[P, Awaitable[R]] | Callable[P, R],
) -> Callable[P, Any]:
    """Decorator mapping `MaacpError` and unexpected exceptions to `ToolError` JSON."""
    if inspect.iscoroutinefunction(fn):

        @functools.wraps(fn)
        async def _async_wrapper(*args: P.args, **kwargs: P.kwargs) -> Any:
            try:
                return await fn(*args, **kwargs)
            except BaseException as exc:
                if isinstance(exc, (KeyboardInterrupt, SystemExit)):
                    raise
                raise to_tool_error(exc) from None

        return _async_wrapper

    @functools.wraps(fn)
    def _sync_wrapper(*args: P.args, **kwargs: P.kwargs) -> Any:
        try:
            return fn(*args, **kwargs)
        except BaseException as exc:
            if isinstance(exc, (KeyboardInterrupt, SystemExit)):
                raise
            raise to_tool_error(exc) from None

    return _sync_wrapper


async def report_progress_safe(
    ctx: Context | None,
    progress: float,
    *,
    total: float | None = None,
    message: str | None = None,
) -> None:
    """Best-effort MCP `notifications/progress` sender (no-op if client omitted progressToken)."""
    if ctx is None:
        return
    try:
        await ctx.report_progress(progress=progress, total=total, message=message)
    except Exception:
        _LOG.debug("Ignoring progress notification failure", exc_info=True)


__all__ = [
    "MaacpToolResult",
    "build_device_control_result",
    "error_envelope",
    "ok_envelope",
    "report_progress_safe",
    "to_tool_error",
    "tool_guard",
]
