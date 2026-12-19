# SPDX-License-Identifier: AGPL-3.0-only
"""Unit tests and Hypothesis fuzz tests for `maacp.instance.control_dsl`."""

from __future__ import annotations

import asyncio
import io
import json
from typing import Any

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st
from mcp.types import ImageContent, TextContent
from PIL import Image

from maacp.errors import ErrorCode, MaacpError
from maacp.instance.adb import KEY_NAME_MAP
from maacp.instance.control_dsl import (
    MAX_DSL_LINES,
    MAX_SCREENSHOTS_PER_CALL,
    MAX_TYPE_TEXT_LEN,
    BackToHomeCommand,
    CallbackDeviceDriver,
    ClickCommand,
    DslSyntaxError,
    KeyCommand,
    ParsedDsl,
    ScreenshotCommand,
    SwipeCommand,
    TypeCommand,
    WaitCommand,
    execute_dsl,
    has_write_commands,
    parse_dsl,
)
from maacp.instance.coords import CoordMapper
from maacp.instance.state import InstanceState
from maacp.worker.protocol import Size2D


def _make_png_bytes(w: int = 1280, h: int = 720) -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", (w, h), color=(32, 64, 96)).save(buf, format="PNG")
    return buf.getvalue()


# ---------------------------------------------------------------------------
# Parser unit tests
# ---------------------------------------------------------------------------


def test_parse_all_seven_commands_with_comments_and_blank_lines() -> None:
    script = (
        "# Step 1: tap start\r\n"
        "\r\n"
        "  click 640 360  \n"
        "swipe 100 200 500 200\n"
        "swipe 100 200 500 200 800\n"
        "key BACK\n"
        "key KEYCODE_ENTER\n"
        "key 66\n"
        'type "hello \\"world\\"\\\\\\nline2"\n'
        "wait 500\n"
        "wait 0\n"
        "back_to_home\n"
        "screenshot\n"
        "screenshot 640\n"
    )
    parsed = parse_dsl(script)
    assert len(parsed.commands) == 12
    assert isinstance(parsed.commands[0], ClickCommand)
    assert (parsed.commands[0].line, parsed.commands[0].x, parsed.commands[0].y) == (3, 640, 360)
    assert isinstance(parsed.commands[1], SwipeCommand)
    assert parsed.commands[1].duration_ms == 300
    assert isinstance(parsed.commands[2], SwipeCommand)
    assert parsed.commands[2].duration_ms == 800
    assert isinstance(parsed.commands[3], KeyCommand)
    assert parsed.commands[3].resolved_key == "4"
    assert isinstance(parsed.commands[4], KeyCommand)
    assert parsed.commands[4].resolved_key == "KEYCODE_ENTER"
    assert isinstance(parsed.commands[5], KeyCommand)
    assert parsed.commands[5].resolved_key == "66"
    assert isinstance(parsed.commands[6], TypeCommand)
    assert parsed.commands[6].text == 'hello "world"\\\nline2'
    assert isinstance(parsed.commands[7], WaitCommand)
    assert parsed.commands[7].ms == 500
    assert isinstance(parsed.commands[8], WaitCommand)
    assert parsed.commands[8].ms == 0
    assert isinstance(parsed.commands[9], BackToHomeCommand)
    assert isinstance(parsed.commands[10], ScreenshotCommand)
    assert parsed.commands[10].max_side is None
    assert isinstance(parsed.commands[11], ScreenshotCommand)
    assert parsed.commands[11].max_side == 640
    assert parsed.screenshot_count == 2
    assert has_write_commands(parsed) is True


def test_has_write_commands_distinguishes_readonly_and_mutating() -> None:
    readonly = parse_dsl("# inspect only\nscreenshot\nwait 200\nscreenshot 800\n")
    assert has_write_commands(readonly) is False
    assert has_write_commands(readonly.commands) is False

    for write_line in (
        "click 10 20",
        "swipe 1 2 3 4 300",
        "key BACK",
        'type "abc"',
        "back_to_home",
    ):
        parsed = parse_dsl(f"screenshot\n{write_line}\nwait 100")
        assert has_write_commands(parsed) is True


@pytest.mark.parametrize(
    ("script", "expected_line"),
    [
        ("click 10", 1),
        ("click 10 20 30", 1),
        ("click -1 20", 1),
        ("click 10.5 20", 1),
        ("swipe 1 2 3", 1),
        ("swipe 1 2 3 4 49", 1),
        ("swipe 1 2 3 4 10001", 1),
        ("key", 1),
        ("key NO_SUCH_KEY", 1),
        ("key 401", 1),
        ("type", 1),
        ("type unquoted", 1),
        ('type "unterminated', 1),
        ('type "bad\\xescape"', 1),
        ('type "ok" trailing', 1),
        (f'type "{"a" * (MAX_TYPE_TEXT_LEN + 1)}"', 1),
        ("wait -1", 1),
        ("wait 30001", 1),
        ("back_to_home extra", 1),
        ("screenshot 319", 1),
        ("screenshot 2561", 1),
        ("screenshot 640 extra", 1),
        ("# comment\n\nunknown_cmd 1 2", 3),
        ("click 10 20\nwait 100\nbadop", 3),
    ],
)
def test_parse_syntax_errors_report_exact_line_and_schema_invalid(
    script: str,
    expected_line: int,
) -> None:
    with pytest.raises(DslSyntaxError) as exc_info:
        parse_dsl(script)
    err = exc_info.value
    assert err.code == ErrorCode.SCHEMA_INVALID
    assert err.line == expected_line
    assert err.details is not None
    assert err.details["line"] == expected_line
    assert isinstance(err.details["reason"], str) and err.details["reason"]


def test_parse_line_limit_and_screenshot_limit() -> None:
    # Exactly 50 lines OK
    ok_50 = "\n".join("wait 1" for _ in range(MAX_DSL_LINES))
    assert len(parse_dsl(ok_50).commands) == MAX_DSL_LINES

    # 51 lines rejected at line 51
    bad_51 = "\n".join("wait 1" for _ in range(MAX_DSL_LINES + 1))
    with pytest.raises(DslSyntaxError) as exc_lines:
        parse_dsl(bad_51)
    assert exc_lines.value.line == MAX_DSL_LINES + 1

    # Exactly 4 screenshots OK
    ok_4 = "\n".join("screenshot" for _ in range(MAX_SCREENSHOTS_PER_CALL))
    assert parse_dsl(ok_4).screenshot_count == 4

    # 5 explicit screenshots rejected at line 5
    bad_5 = "\n".join("screenshot" for _ in range(MAX_SCREENSHOTS_PER_CALL + 1))
    with pytest.raises(DslSyntaxError) as exc_shots:
        parse_dsl(bad_5)
    assert exc_shots.value.line == 5

    # 4 explicit + screenshot_after=True rejected
    with pytest.raises(DslSyntaxError) as exc_after:
        parse_dsl(ok_4, screenshot_after=True)
    assert exc_after.value.code == ErrorCode.SCHEMA_INVALID


# ---------------------------------------------------------------------------
# Hypothesis fuzz tests on DSL parser
# ---------------------------------------------------------------------------


@settings(max_examples=200, deadline=None)
@given(raw_text=st.text(max_size=400))
def test_hypothesis_fuzz_arbitrary_input_never_crashes_parser(raw_text: str) -> None:
    """Arbitrary Unicode inputs must either parse cleanly or raise `DslSyntaxError`."""
    try:
        parsed = parse_dsl(raw_text)
    except DslSyntaxError as err:
        assert err.code == ErrorCode.SCHEMA_INVALID
        assert err.line >= 1
        assert err.details is not None
        assert err.details["line"] == err.line
        assert bool(err.reason)
    else:
        assert isinstance(parsed, ParsedDsl)
        assert parsed.screenshot_count <= MAX_SCREENSHOTS_PER_CALL
        assert parsed.total_lines <= MAX_DSL_LINES


def _escape_for_dsl(text: str) -> str:
    return text.replace("\\", "\\\\").replace('"', '\\"').replace("\n", "\\n")


_valid_type_text = st.text(
    alphabet=st.characters(blacklist_categories=("Cs",), blacklist_characters=("\r",)),
    max_size=60,
)

_valid_cmd_strategy = st.one_of(
    st.tuples(st.integers(0, 4096), st.integers(0, 4096)).map(
        lambda xy: (f"click {xy[0]} {xy[1]}", True, False)
    ),
    st.tuples(
        st.integers(0, 4096),
        st.integers(0, 4096),
        st.integers(0, 4096),
        st.integers(0, 4096),
        st.one_of(st.none(), st.integers(50, 10000)),
    ).map(
        lambda t: (
            f"swipe {t[0]} {t[1]} {t[2]} {t[3]}" + (f" {t[4]}" if t[4] is not None else ""),
            True,
            False,
        )
    ),
    st.one_of(
        st.sampled_from(sorted(KEY_NAME_MAP)),
        st.integers(0, 400).map(str),
        st.just("KEYCODE_SPACE"),
    ).map(lambda k: (f"key {k}", True, False)),
    _valid_type_text.map(lambda s: (f'type "{_escape_for_dsl(s)}"', True, False)),
    st.integers(0, 30000).map(lambda ms: (f"wait {ms}", False, False)),
    st.just(("back_to_home", True, False)),
    st.one_of(st.none(), st.integers(320, 2560)).map(
        lambda m: (f"screenshot {m}" if m is not None else "screenshot", False, True)
    ),
    st.just(("# comment line", False, False)),
    st.just(("", False, False)),
)


@settings(max_examples=150, deadline=None)
@given(items=st.lists(_valid_cmd_strategy, min_size=0, max_size=30))
def test_hypothesis_generated_valid_scripts_roundtrip_invariants(
    items: list[tuple[str, bool, bool]],
) -> None:
    """Valid generated DSL batches respect write flags and screenshot limits."""
    # Cap screenshots at 4 so the generated script is guaranteed valid
    filtered: list[tuple[str, bool, bool]] = []
    shots = 0
    for line, is_write, is_shot in items:
        if is_shot:
            if shots >= MAX_SCREENSHOTS_PER_CALL:
                continue
            shots += 1
        filtered.append((line, is_write, is_shot))

    script = "\n".join(line for line, _, _ in filtered)
    parsed = parse_dsl(script)

    expected_writes = any(is_write for _, is_write, _ in filtered)
    assert has_write_commands(parsed) is expected_writes
    assert parsed.screenshot_count == shots


# ---------------------------------------------------------------------------
# Async executor tests
# ---------------------------------------------------------------------------


def _make_recording_driver(
    *,
    png_bytes: bytes | None = None,
    fail_on_type: MaacpError | None = None,
    slow_click_s: float = 0.0,
) -> tuple[CallbackDeviceDriver, list[tuple[str, Any]]]:
    events: list[tuple[str, Any]] = []
    frame_bytes = png_bytes or _make_png_bytes(1280, 720)

    async def on_click(x: int, y: int) -> None:
        if slow_click_s > 0:
            await asyncio.sleep(slow_click_s)
        events.append(("click", (x, y)))

    async def on_swipe(x1: int, y1: int, x2: int, y2: int, dur: int) -> None:
        events.append(("swipe", (x1, y1, x2, y2, dur)))

    async def on_key(key: str) -> None:
        events.append(("key", key))

    async def on_type(text: str) -> None:
        if fail_on_type is not None:
            raise fail_on_type
        events.append(("type", text))

    async def on_back() -> None:
        events.append(("back_to_home", None))

    async def on_screencap(fresh: bool) -> bytes:
        events.append(("screencap", fresh))
        return frame_bytes

    driver = CallbackDeviceDriver(
        on_click=on_click,
        on_swipe=on_swipe,
        on_key_event=on_key,
        on_input_text=on_type,
        on_back_to_home=on_back,
        on_screencap=on_screencap,
    )
    return driver, events


async def test_execute_dsl_happy_path_coords_and_screenshot_after() -> None:
    driver, events = _make_recording_driver(png_bytes=_make_png_bytes(1280, 720))
    coords = CoordMapper(
        core_frame=Size2D(1280, 720),
        device_resolution=Size2D(1920, 1080),
    )

    sleeps: list[float] = []

    async def fake_sleep(sec: float) -> None:
        sleeps.append(sec)

    script = "\n".join(
        [
            "screenshot 640",
            "click 320 180",
            "swipe 100 100 500 100 400",
            "key BACK",
            'type "arknights"',
            "wait 250",
            "back_to_home",
        ]
    )

    result = await execute_dsl(
        script,
        driver=driver,
        coords=coords,
        instance_id="mumu-16384",
        instance_state=InstanceState.IDLE,
        coord_space="screenshot",
        screenshot_after=True,
        default_max_side=1280,
        image_format="jpeg",
        sleep_fn=fake_sleep,
    )

    assert result.ok is True
    assert result.executed == 8
    assert result.failed_at is None
    assert len(result.frames) == 2
    assert len(result.images) == 2
    assert result.frames[0]["w"] == 640
    assert result.frames[0]["h"] == 360
    assert result.frames[0]["cached"] is False
    assert result.frames[0]["resource_uri"] == "maa://instance/mumu-16384/screenshot"
    assert result.frames[1]["w"] == 1280
    assert result.frames[1]["h"] == 720

    # After `screenshot 640` updated coords.last_screenshot to 640x360:
    # - click (320, 180) mapped to core (640, 360)
    # - swipe (100, 100) -> (500, 100) mapped to device (300, 300) -> (1500, 300)
    assert events == [
        ("screencap", True),
        ("click", (640, 360)),
        ("swipe", (300, 300, 1500, 300, 400)),
        ("key", "4"),
        ("type", "arknights"),
        ("back_to_home", None),
        ("screencap", True),
    ]
    assert sleeps == [0.25]
    assert all(line.startswith("✓ ") for line in result.log_lines)

    # Verify MCP multi-content assembly
    tool_res = result.to_tool_result()
    assert tool_res.is_error is False
    assert len(tool_res.content) == 4  # 2 TextContent + 2 ImageContent
    assert isinstance(tool_res.content[0], TextContent)
    assert isinstance(tool_res.content[1], TextContent)
    payload = json.loads(tool_res.content[1].text)
    assert payload["ok"] is True
    assert payload["executed"] == 8
    assert isinstance(tool_res.content[2], ImageContent)
    assert tool_res.content[2].mimeType == "image/jpeg"


async def test_execute_dsl_running_state_atomic_busy_and_readonly_cached() -> None:
    driver, events = _make_recording_driver()
    coords = CoordMapper()

    # Batch containing a write after a screenshot MUST be rejected atomically before ANY execution
    with pytest.raises(MaacpError) as exc_busy:
        await execute_dsl(
            "screenshot\nclick 100 100",
            driver=driver,
            coords=coords,
            instance_id="mumu-16384",
            instance_state=InstanceState.RUNNING,
            active_run_id="run_01JTEST",
        )
    assert exc_busy.value.code == ErrorCode.BUSY
    assert exc_busy.value.details is not None
    assert exc_busy.value.details["run_id"] == "run_01JTEST"
    assert events == []

    # Read-only batch in Running state executes and requests cached frame (`fresh=False`)
    async def noop_sleep(sec: float) -> None:
        del sec

    ro_result = await execute_dsl(
        "wait 100\nscreenshot",
        driver=driver,
        coords=coords,
        instance_id="mumu-16384",
        instance_state=InstanceState.RUNNING,
        active_run_id="run_01JTEST",
        sleep_fn=noop_sleep,
    )
    assert ro_result.ok is True
    assert ro_result.executed == 2
    assert events == [("screencap", False)]
    assert ro_result.frames[0]["cached"] is True


async def test_execute_dsl_disconnected_rejected() -> None:
    driver, events = _make_recording_driver()
    with pytest.raises(MaacpError) as exc_info:
        await execute_dsl(
            "screenshot",
            driver=driver,
            coords=CoordMapper(),
            instance_id="mumu-16384",
            instance_state=InstanceState.DISCONNECTED,
        )
    assert exc_info.value.code == ErrorCode.NOT_CONNECTED
    assert events == []


async def test_execute_dsl_stops_on_first_error_and_preserves_prior_results() -> None:
    err = MaacpError(
        ErrorCode.UNSUPPORTED_TEXT,
        "未检测到 ADBKeyBoard 输入法",
        hint="请安装 ADBKeyBoard",
    )
    driver, events = _make_recording_driver(fail_on_type=err)
    coords = CoordMapper()

    script = 'screenshot\nclick 640 360\ntype "你好"\nkey BACK'
    res = await execute_dsl(
        script,
        driver=driver,
        coords=coords,
        instance_id="mumu-16384",
        instance_state=InstanceState.IDLE,
    )

    assert res.ok is False
    assert res.executed == 2
    assert len(res.frames) == 1
    assert len(res.images) == 1
    assert res.failed_at is not None
    assert res.failed_at["line"] == 3
    assert res.failed_at["code"] == "UNSUPPORTED_TEXT"
    assert res.failed_at["hint"] == "请安装 ADBKeyBoard"
    assert res.log_lines == [
        "✓ screenshot",
        "✓ click 640 360",
        '✗ type "你好": UNSUPPORTED_TEXT (未检测到 ADBKeyBoard 输入法)',
    ]
    # `key BACK` on line 4 was never executed
    assert events == [("screencap", True), ("click", (640, 360))]

    tool_res = res.to_tool_result()
    assert tool_res.is_error is True
    assert len(tool_res.content) == 3  # 2 TextContent + 1 captured ImageContent


async def test_execute_dsl_enforces_timeout_budget() -> None:
    driver, _ = _make_recording_driver(slow_click_s=0.3)
    coords = CoordMapper()

    res = await execute_dsl(
        "click 100 100\nclick 200 200",
        driver=driver,
        coords=coords,
        instance_id="mumu-16384",
        timeout_s=0.05,
    )
    assert res.ok is False
    assert res.executed == 0
    assert res.failed_at is not None
    assert res.failed_at["code"] == "TIMEOUT"
    assert res.log_lines[0].startswith("✗ click 100 100: TIMEOUT")

    # Also test remaining-budget check against wait command using deterministic clock
    now = [0.0]

    def clock() -> float:
        return now[0]

    async def fast_sleep(sec: float) -> None:
        now[0] += sec

    fast_driver, _ = _make_recording_driver()
    res2 = await execute_dsl(
        "wait 30000\nwait 30000",
        driver=fast_driver,
        coords=CoordMapper(),
        instance_id="mumu-16384",
        timeout_s=55.0,
        sleep_fn=fast_sleep,
        clock_fn=clock,
    )
    assert res2.ok is False
    assert res2.executed == 1
    assert res2.failed_at is not None
    assert res2.failed_at["line"] == 2
    assert res2.failed_at["code"] == "TIMEOUT"
