# SPDX-License-Identifier: AGPL-3.0-only
"""BrowserMCP-style `device_control` DSL parser and async batch executor.

Strictly aligned with ARCHITECTURE.md §5.4 and MCP_SPEC.md §2.5:
- Multi-line DSL (<= 50 lines, `#` comments, blank lines ignored)
- 7 commands: `click`, `swipe`, `key`, `type`, `wait`, `back_to_home`, `screenshot`
- Exact 1-based line numbers on syntax errors (`ErrorCode.SCHEMA_INVALID`)
- `has_write_commands()` for atomic `BUSY` rejection when instance is `Running`
- Async executor with stop-on-first-error, `✓`/`✗` log lines, `screenshot_after`,
  max 4 screenshots per call, 55s total timeout cap, and callback/driver injection
"""

from __future__ import annotations

import asyncio
import re
import time
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass, field
from typing import Any, Protocol, runtime_checkable

from maacp.errors import ErrorCode, MaacpError
from maacp.instance.adb import MAX_SWIPE_DURATION_MS, MIN_SWIPE_DURATION_MS, resolve_keycode
from maacp.instance.coords import CoordMapper, CoordSpace, validate_coord_space
from maacp.instance.imaging import (
    DEFAULT_JPEG_QUALITY,
    DEFAULT_MAX_SIDE,
    MAX_MAX_SIDE,
    MIN_MAX_SIDE,
    ImageFormat,
    decode_image_size,
    encode_screenshot,
    validate_image_format,
    validate_jpeg_quality,
    validate_max_side,
)
from maacp.instance.state import FrameInfo, InstanceState
from maacp.mcp.envelope import MaacpToolResult, build_device_control_result
from maacp.util.platform import utc_now_iso

MAX_DSL_LINES = 50
MAX_TYPE_TEXT_LEN = 500
MIN_WAIT_MS = 0
MAX_WAIT_MS = 30_000
DEFAULT_SWIPE_DURATION_MS = 300
MAX_SCREENSHOTS_PER_CALL = 4
MAX_BATCH_TIMEOUT_S = 55.0

_ASCII_INT_RE = re.compile(r"^-?[0-9]+$")


class DslSyntaxError(MaacpError):
    """DSL syntax error mapped to canonical `ErrorCode.SCHEMA_INVALID{line, reason}`."""

    def __init__(self, line: int, reason: str) -> None:
        self.line = line
        self.reason = reason
        super().__init__(
            ErrorCode.SCHEMA_INVALID,
            f"DSL syntax error on line {line}: {reason}",
            details={
                "line": line,
                "reason": reason,
                "errors": [{"pointer": f"/commands/line/{line}", "message": reason}],
            },
            hint=(
                "检查 device_control 命令语法"
                "（支持 click/swipe/key/type/wait/back_to_home/screenshot）"
            ),
        )


# ---------------------------------------------------------------------------
# Parsed AST nodes
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class ClickCommand:
    line: int
    raw: str
    x: int
    y: int

    @property
    def is_write(self) -> bool:
        return True


@dataclass(frozen=True, slots=True)
class SwipeCommand:
    line: int
    raw: str
    x1: int
    y1: int
    x2: int
    y2: int
    duration_ms: int = DEFAULT_SWIPE_DURATION_MS

    @property
    def is_write(self) -> bool:
        return True


@dataclass(frozen=True, slots=True)
class KeyCommand:
    line: int
    raw: str
    key: str
    resolved_key: str

    @property
    def is_write(self) -> bool:
        return True


@dataclass(frozen=True, slots=True)
class TypeCommand:
    line: int
    raw: str
    text: str

    @property
    def is_write(self) -> bool:
        return True


@dataclass(frozen=True, slots=True)
class WaitCommand:
    line: int
    raw: str
    ms: int

    @property
    def is_write(self) -> bool:
        return False


@dataclass(frozen=True, slots=True)
class BackToHomeCommand:
    line: int
    raw: str

    @property
    def is_write(self) -> bool:
        return True


@dataclass(frozen=True, slots=True)
class ScreenshotCommand:
    line: int
    raw: str
    max_side: int | None = None

    @property
    def is_write(self) -> bool:
        return False


DslCommand = (
    ClickCommand
    | SwipeCommand
    | KeyCommand
    | TypeCommand
    | WaitCommand
    | BackToHomeCommand
    | ScreenshotCommand
)


@dataclass(frozen=True, slots=True)
class ParsedDsl:
    """Validated sequence of DSL commands parsed from a multi-line script."""

    commands: tuple[DslCommand, ...]
    total_lines: int

    @property
    def screenshot_count(self) -> int:
        return sum(1 for cmd in self.commands if isinstance(cmd, ScreenshotCommand))

    @property
    def has_writes(self) -> bool:
        return any(cmd.is_write for cmd in self.commands)


# ---------------------------------------------------------------------------
# Parser implementation
# ---------------------------------------------------------------------------


def _parse_int_token(token: str, *, line: int, label: str) -> int:
    if not _ASCII_INT_RE.match(token):
        raise DslSyntaxError(line, f"{label} must be an integer, got {token!r}")
    return int(token)


def _parse_quoted_text(rest: str, *, line: int) -> str:
    """Parse a double-quoted string supporting `\\\"`, `\\\\`, and `\\n` escapes."""
    if not rest.startswith('"'):
        raise DslSyntaxError(line, 'type argument must be enclosed in double quotes ("...")')

    chars: list[str] = []
    i = 1
    n = len(rest)
    closed = False
    while i < n:
        ch = rest[i]
        if ch == '"':
            closed = True
            i += 1
            break
        if ch == "\\":
            if i + 1 >= n:
                raise DslSyntaxError(line, "unterminated escape sequence in type string")
            nxt = rest[i + 1]
            if nxt == '"':
                chars.append('"')
            elif nxt == "\\":
                chars.append("\\")
            elif nxt == "n":
                chars.append("\n")
            else:
                raise DslSyntaxError(
                    line,
                    f"unsupported escape sequence '\\{nxt}' in type string "
                    '(only \\", \\\\, \\n are allowed)',
                )
            i += 2
        else:
            chars.append(ch)
            i += 1

    if not closed:
        raise DslSyntaxError(line, "unterminated double-quoted string in type command")

    trailing = rest[i:].strip()
    if trailing:
        raise DslSyntaxError(
            line,
            f"unexpected trailing characters after closing quote: {trailing!r}",
        )

    decoded = "".join(chars)
    if len(decoded) > MAX_TYPE_TEXT_LEN:
        raise DslSyntaxError(
            line,
            f"type text length {len(decoded)} exceeds maximum of {MAX_TYPE_TEXT_LEN} characters",
        )
    return decoded


def _parse_line(line_text: str, *, lineno: int) -> DslCommand | None:
    stripped = line_text.strip()
    if not stripped or stripped.startswith("#"):
        return None

    # Extract leading command keyword separated by ASCII whitespace
    parts = stripped.split(None, 1)
    op = parts[0]
    rest = parts[1].strip() if len(parts) > 1 else ""

    if op == "click":
        tokens = rest.split() if rest else []
        if len(tokens) != 2:
            raise DslSyntaxError(lineno, f"click requires 2 arguments (<x> <y>), got {len(tokens)}")
        x = _parse_int_token(tokens[0], line=lineno, label="x")
        y = _parse_int_token(tokens[1], line=lineno, label="y")
        if x < 0 or y < 0:
            raise DslSyntaxError(lineno, f"click coordinates must be non-negative, got ({x}, {y})")
        return ClickCommand(line=lineno, raw=stripped, x=x, y=y)

    if op == "swipe":
        tokens = rest.split() if rest else []
        if len(tokens) not in (4, 5):
            raise DslSyntaxError(
                lineno,
                f"swipe requires 4 or 5 arguments (<x1> <y1> <x2> <y2> [duration_ms]), "
                f"got {len(tokens)}",
            )
        x1 = _parse_int_token(tokens[0], line=lineno, label="x1")
        y1 = _parse_int_token(tokens[1], line=lineno, label="y1")
        x2 = _parse_int_token(tokens[2], line=lineno, label="x2")
        y2 = _parse_int_token(tokens[3], line=lineno, label="y2")
        if x1 < 0 or y1 < 0 or x2 < 0 or y2 < 0:
            raise DslSyntaxError(
                lineno,
                f"swipe coordinates must be non-negative, got ({x1}, {y1}) -> ({x2}, {y2})",
            )
        duration_ms = DEFAULT_SWIPE_DURATION_MS
        if len(tokens) == 5:
            duration_ms = _parse_int_token(tokens[4], line=lineno, label="duration_ms")
            if not (MIN_SWIPE_DURATION_MS <= duration_ms <= MAX_SWIPE_DURATION_MS):
                raise DslSyntaxError(
                    lineno,
                    f"swipe duration_ms must be in {MIN_SWIPE_DURATION_MS}.."
                    f"{MAX_SWIPE_DURATION_MS}, got {duration_ms}",
                )
        return SwipeCommand(
            line=lineno,
            raw=stripped,
            x1=x1,
            y1=y1,
            x2=x2,
            y2=y2,
            duration_ms=duration_ms,
        )

    if op == "key":
        tokens = rest.split() if rest else []
        if len(tokens) != 1:
            raise DslSyntaxError(
                lineno,
                f"key requires 1 argument (<name|keycode>), got {len(tokens)}",
            )
        raw_key = tokens[0]
        try:
            resolved = resolve_keycode(raw_key)
        except MaacpError as exc:
            raise DslSyntaxError(lineno, exc.message) from exc
        return KeyCommand(line=lineno, raw=stripped, key=raw_key, resolved_key=resolved)

    if op == "type":
        if not rest:
            raise DslSyntaxError(lineno, 'type requires a double-quoted argument: type "<text>"')
        decoded = _parse_quoted_text(rest, line=lineno)
        return TypeCommand(line=lineno, raw=stripped, text=decoded)

    if op == "wait":
        tokens = rest.split() if rest else []
        if len(tokens) != 1:
            raise DslSyntaxError(lineno, f"wait requires 1 argument (<ms>), got {len(tokens)}")
        ms = _parse_int_token(tokens[0], line=lineno, label="ms")
        if not (MIN_WAIT_MS <= ms <= MAX_WAIT_MS):
            raise DslSyntaxError(
                lineno,
                f"wait ms must be in {MIN_WAIT_MS}..{MAX_WAIT_MS}, got {ms}",
            )
        return WaitCommand(line=lineno, raw=stripped, ms=ms)

    if op == "back_to_home":
        if rest:
            raise DslSyntaxError(lineno, f"back_to_home takes no arguments, got {rest!r}")
        return BackToHomeCommand(line=lineno, raw=stripped)

    if op == "screenshot":
        tokens = rest.split() if rest else []
        if len(tokens) > 1:
            raise DslSyntaxError(
                lineno,
                f"screenshot takes at most 1 argument ([max_side]), got {len(tokens)}",
            )
        max_side: int | None = None
        if len(tokens) == 1:
            max_side = _parse_int_token(tokens[0], line=lineno, label="max_side")
            if not (MIN_MAX_SIDE <= max_side <= MAX_MAX_SIDE):
                raise DslSyntaxError(
                    lineno,
                    f"screenshot max_side must be in {MIN_MAX_SIDE}..{MAX_MAX_SIDE}, "
                    f"got {max_side}",
                )
        return ScreenshotCommand(line=lineno, raw=stripped, max_side=max_side)

    raise DslSyntaxError(lineno, f"unknown command: {op!r}")


def parse_dsl(commands: str, *, screenshot_after: bool = False) -> ParsedDsl:
    """Parse and validate a full `device_control` DSL script before any execution."""
    if not isinstance(commands, str):
        raise DslSyntaxError(1, f"commands must be a string, got {type(commands).__name__}")

    normalized = commands.replace("\r\n", "\n").replace("\r", "\n")
    raw_lines = normalized.split("\n") if normalized else []
    if len(raw_lines) > MAX_DSL_LINES:
        raise DslSyntaxError(
            MAX_DSL_LINES + 1,
            f"DSL script has {len(raw_lines)} lines, exceeding limit of {MAX_DSL_LINES}",
        )

    parsed_cmds: list[DslCommand] = []
    screenshot_seen = 0
    for lineno, raw_line in enumerate(raw_lines, start=1):
        cmd = _parse_line(raw_line, lineno=lineno)
        if cmd is None:
            continue
        if isinstance(cmd, ScreenshotCommand):
            screenshot_seen += 1
            if screenshot_seen > MAX_SCREENSHOTS_PER_CALL:
                raise DslSyntaxError(
                    lineno,
                    f"too many screenshot commands (maximum {MAX_SCREENSHOTS_PER_CALL} per call)",
                )
        parsed_cmds.append(cmd)

    total_screenshots = screenshot_seen + (1 if screenshot_after else 0)
    if total_screenshots > MAX_SCREENSHOTS_PER_CALL:
        last_line = parsed_cmds[-1].line if parsed_cmds else 1
        raise DslSyntaxError(
            last_line,
            f"total screenshots ({total_screenshots}, including screenshot_after=true) "
            f"exceeds maximum of {MAX_SCREENSHOTS_PER_CALL} per call",
        )

    return ParsedDsl(commands=tuple(parsed_cmds), total_lines=len(raw_lines))


def has_write_commands(parsed: ParsedDsl | Sequence[DslCommand]) -> bool:
    """Return True if the parsed DSL batch contains any mutating device command."""
    if isinstance(parsed, ParsedDsl):
        return parsed.has_writes
    return any(cmd.is_write for cmd in parsed)


# ---------------------------------------------------------------------------
# Driver protocol & executor
# ---------------------------------------------------------------------------


@runtime_checkable
class DeviceControlDriver(Protocol):
    """Decoupled async execution hooks for `execute_dsl` (WorkerHandle + AdbHelper)."""

    async def click(self, x: int, y: int) -> None: ...

    async def swipe(self, x1: int, y1: int, x2: int, y2: int, duration_ms: int) -> None: ...

    async def key_event(self, key: str) -> None: ...

    async def input_text(self, text: str) -> None: ...

    async def back_to_home(self) -> None: ...

    async def screencap(self, *, fresh: bool) -> bytes: ...


@dataclass(slots=True)
class CallbackDeviceDriver:
    """Callback-based `DeviceControlDriver` for easy unit testing and W2/W8 wiring."""

    on_click: Callable[[int, int], Awaitable[None]]
    on_swipe: Callable[[int, int, int, int, int], Awaitable[None]]
    on_key_event: Callable[[str], Awaitable[None]]
    on_input_text: Callable[[str], Awaitable[None]]
    on_back_to_home: Callable[[], Awaitable[None]]
    on_screencap: Callable[[bool], Awaitable[bytes]]

    async def click(self, x: int, y: int) -> None:
        await self.on_click(x, y)

    async def swipe(self, x1: int, y1: int, x2: int, y2: int, duration_ms: int) -> None:
        await self.on_swipe(x1, y1, x2, y2, duration_ms)

    async def key_event(self, key: str) -> None:
        await self.on_key_event(key)

    async def input_text(self, text: str) -> None:
        await self.on_input_text(text)

    async def back_to_home(self) -> None:
        await self.on_back_to_home()

    async def screencap(self, *, fresh: bool) -> bytes:
        return await self.on_screencap(fresh)


@dataclass(slots=True)
class DslExecutionResult:
    """Structured output of `execute_dsl` matching MCP_SPEC.md §2.5."""

    ok: bool
    executed: int
    log_lines: list[str] = field(default_factory=list)
    failed_at: dict[str, Any] | None = None
    frames: list[dict[str, Any]] = field(default_factory=list)
    images: list[tuple[bytes, str]] = field(default_factory=list)
    last_frame: FrameInfo | None = None

    def to_payload(self) -> dict[str, Any]:
        """Serialize TextContent #2 JSON metadata per MCP_SPEC.md §2.5."""
        payload: dict[str, Any] = {
            "ok": self.ok,
            "executed": self.executed,
            "frames": list(self.frames),
        }
        if self.failed_at is not None:
            payload["failed_at"] = dict(self.failed_at)
        return payload

    def to_tool_result(self) -> MaacpToolResult:
        """Assemble FastMCP multi-content result (TextContent×2 + ImageContent×n)."""
        return build_device_control_result(
            self.log_lines,
            self.to_payload(),
            images=self.images,
            is_error=not self.ok,
        )


def _format_failure_record(cmd: DslCommand, err: MaacpError) -> dict[str, Any]:
    record: dict[str, Any] = {
        "line": cmd.line,
        "code": err.code.value,
        "message": err.message,
    }
    if err.hint is not None:
        record["hint"] = err.hint
    if err.details is not None:
        record["details"] = err.details
    return record


async def execute_dsl(
    commands: str | ParsedDsl,
    *,
    driver: DeviceControlDriver,
    coords: CoordMapper,
    instance_id: str,
    instance_state: InstanceState = InstanceState.IDLE,
    active_run_id: str | None = None,
    coord_space: CoordSpace = "screenshot",
    screenshot_after: bool = False,
    max_side: int | None = None,
    default_max_side: int = DEFAULT_MAX_SIDE,
    image_format: ImageFormat = "jpeg",
    jpeg_quality: int = DEFAULT_JPEG_QUALITY,
    timeout_s: float = MAX_BATCH_TIMEOUT_S,
    sleep_fn: Callable[[float], Awaitable[None]] = asyncio.sleep,
    clock_fn: Callable[[], float] = time.monotonic,
) -> DslExecutionResult:
    """Parse, validate, and execute a `device_control` DSL batch.

    Pre-execution atomic checks (zero lines run if any fails):
    1. Parameter validation (`coord_space`, `max_side`, `image_format`, `jpeg_quality`)
    2. Full DSL syntax parsing (`DslSyntaxError` / `ErrorCode.SCHEMA_INVALID`)
    3. Instance state check (`NOT_CONNECTED` if Disconnected; `BUSY` if Running with writes)

    Execution semantics:
    - Runs line by line; stops immediately on the first error
    - Appends `✓ <line>` or `✗ <line>: <code> (<message>)` to `log_lines`
    - Enforces total batch time budget capped at 55s (`ErrorCode.TIMEOUT`)
    - Updates `coords.last_screenshot` after every `screenshot` command
    """
    validated_space = validate_coord_space(coord_space)
    effective_max_side = validate_max_side(max_side if max_side is not None else default_max_side)
    validated_format = validate_image_format(image_format)
    validated_quality = validate_jpeg_quality(jpeg_quality)

    if isinstance(commands, ParsedDsl):
        parsed = commands
        total_shots = parsed.screenshot_count + (1 if screenshot_after else 0)
        if total_shots > MAX_SCREENSHOTS_PER_CALL:
            last_line = parsed.commands[-1].line if parsed.commands else 1
            raise DslSyntaxError(
                last_line,
                f"total screenshots ({total_shots}, including screenshot_after=true) "
                f"exceeds maximum of {MAX_SCREENSHOTS_PER_CALL} per call",
            )
    else:
        parsed = parse_dsl(commands, screenshot_after=screenshot_after)

    if instance_state == InstanceState.DISCONNECTED:
        raise MaacpError(
            ErrorCode.NOT_CONNECTED,
            f"Instance {instance_id!r} is not connected",
            details={"instance_id": instance_id, "state": instance_state.value},
            hint="先调用 instance_connect 连接设备",
        )

    if instance_state == InstanceState.RUNNING and has_write_commands(parsed):
        details: dict[str, Any] = {"instance_id": instance_id}
        if active_run_id is not None:
            details["run_id"] = active_run_id
        raise MaacpError(
            ErrorCode.BUSY,
            f"Instance {instance_id!r} is currently Running; write commands are rejected",
            details=details,
            hint="实例运行中仅允许 screenshot 与 wait；如需写入请先等待 run_wait 或调用 run_stop",
        )

    queue: list[DslCommand] = list(parsed.commands)
    if screenshot_after:
        after_line = parsed.total_lines + 1 if parsed.total_lines > 0 else 1
        queue.append(ScreenshotCommand(line=after_line, raw="screenshot", max_side=None))

    budget_s = min(float(timeout_s), MAX_BATCH_TIMEOUT_S)
    if budget_s <= 0:
        budget_s = MAX_BATCH_TIMEOUT_S
    deadline = clock_fn() + budget_s

    log_lines: list[str] = []
    frames: list[dict[str, Any]] = []
    images: list[tuple[bytes, str]] = []
    last_frame: FrameInfo | None = None
    executed = 0
    failed_at: dict[str, Any] | None = None

    for cmd in queue:
        remaining = deadline - clock_fn()
        if remaining <= 0:
            err = MaacpError(
                ErrorCode.TIMEOUT,
                f"device_control batch exceeded {budget_s:.1f}s timeout",
                details={"timeout_s": budget_s, "executed": executed},
            )
            log_lines.append(f"✗ {cmd.raw}: {err.code.value} ({err.message})")
            failed_at = _format_failure_record(cmd, err)
            break

        try:
            if isinstance(cmd, ClickCommand):
                cx, cy = coords.to_core(cmd.x, cmd.y, coord_space=validated_space)
                await asyncio.wait_for(driver.click(cx, cy), timeout=remaining)

            elif isinstance(cmd, SwipeCommand):
                dx1, dy1, dx2, dy2 = coords.map_swipe(
                    cmd.x1,
                    cmd.y1,
                    cmd.x2,
                    cmd.y2,
                    coord_space=validated_space,
                )
                await asyncio.wait_for(
                    driver.swipe(dx1, dy1, dx2, dy2, cmd.duration_ms),
                    timeout=remaining,
                )

            elif isinstance(cmd, KeyCommand):
                await asyncio.wait_for(driver.key_event(cmd.resolved_key), timeout=remaining)

            elif isinstance(cmd, TypeCommand):
                await asyncio.wait_for(driver.input_text(cmd.text), timeout=remaining)

            elif isinstance(cmd, WaitCommand):
                delay_s = cmd.ms / 1000.0
                if delay_s > remaining:
                    raise TimeoutError
                await asyncio.wait_for(sleep_fn(delay_s), timeout=remaining)

            elif isinstance(cmd, BackToHomeCommand):
                await asyncio.wait_for(driver.back_to_home(), timeout=remaining)

            elif isinstance(cmd, ScreenshotCommand):
                is_cached = instance_state == InstanceState.RUNNING
                raw_png = await asyncio.wait_for(
                    driver.screencap(fresh=not is_cached),
                    timeout=remaining,
                )
                core_w, core_h = decode_image_size(raw_png)
                coords.update_core_frame(core_w, core_h)

                shot_max_side = cmd.max_side if cmd.max_side is not None else effective_max_side
                img_bytes, mime_type, out_w, out_h = encode_screenshot(
                    raw_png,
                    max_side=shot_max_side,
                    image_format=validated_format,
                    quality=validated_quality,
                )
                coords.update_screenshot_size(out_w, out_h)

                dev_size = coords.device_resolution
                frame_info = FrameInfo(
                    w=out_w,
                    h=out_h,
                    ts=utc_now_iso(),
                    core_w=core_w,
                    core_h=core_h,
                    device_w=dev_size.w if dev_size is not None else None,
                    device_h=dev_size.h if dev_size is not None else None,
                    cached=is_cached,
                    mime=mime_type,
                )
                frame_idx = len(frames)
                frames.append(frame_info.to_control_dict(index=frame_idx, instance_id=instance_id))
                images.append((img_bytes, mime_type))
                last_frame = frame_info

        except TimeoutError:
            err = MaacpError(
                ErrorCode.TIMEOUT,
                f"device_control batch exceeded {budget_s:.1f}s timeout",
                details={"timeout_s": budget_s, "executed": executed},
            )
            log_lines.append(f"✗ {cmd.raw}: {err.code.value} ({err.message})")
            failed_at = _format_failure_record(cmd, err)
            break
        except MaacpError as err:
            log_lines.append(f"✗ {cmd.raw}: {err.code.value} ({err.message})")
            failed_at = _format_failure_record(cmd, err)
            break
        except Exception as exc:
            err = MaacpError(
                ErrorCode.INTERNAL,
                f"Unexpected error executing {cmd.raw!r}: {exc}",
            )
            log_lines.append(f"✗ {cmd.raw}: {err.code.value} ({err.message})")
            failed_at = _format_failure_record(cmd, err)
            break

        log_lines.append(f"✓ {cmd.raw}")
        executed += 1

    return DslExecutionResult(
        ok=failed_at is None,
        executed=executed,
        log_lines=log_lines,
        failed_at=failed_at,
        frames=frames,
        images=images,
        last_frame=last_frame,
    )


__all__ = [
    "DEFAULT_SWIPE_DURATION_MS",
    "MAX_BATCH_TIMEOUT_S",
    "MAX_DSL_LINES",
    "MAX_SCREENSHOTS_PER_CALL",
    "MAX_TYPE_TEXT_LEN",
    "MAX_WAIT_MS",
    "MIN_WAIT_MS",
    "BackToHomeCommand",
    "CallbackDeviceDriver",
    "ClickCommand",
    "DeviceControlDriver",
    "DslCommand",
    "DslExecutionResult",
    "DslSyntaxError",
    "KeyCommand",
    "ParsedDsl",
    "ScreenshotCommand",
    "SwipeCommand",
    "TypeCommand",
    "WaitCommand",
    "execute_dsl",
    "has_write_commands",
    "parse_dsl",
]
