# SPDX-License-Identifier: AGPL-3.0-only
"""Unit tests for `maacp.instance.adb` (locator, exec, swipe, key_event, input_text, wm_size)."""

from __future__ import annotations

import base64
import sys
from pathlib import Path
from typing import Any

import pytest

from maacp.errors import ErrorCode, MaacpError
from maacp.instance.adb import (
    ADB_KEYBOARD_IME,
    ADB_TEXT_ESCAPE_CHARS,
    KEY_NAME_MAP,
    AdbExecResult,
    AdbHelper,
    escape_adb_input_text,
    locate_adb,
    parse_adb_devices_output,
    parse_adb_version_output,
    parse_wm_size_output,
    resolve_keycode,
)
from maacp.paths import Paths
from maacp.util.platform import PlatformInfo
from maacp.worker.protocol import Size2D

# ---------------------------------------------------------------------------
# ADB binary locator precedence tests
# ---------------------------------------------------------------------------


def _touch_exec(path: Path) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    path.chmod(0o755)
    return path


def test_locate_adb_full_precedence(tmp_path: Path) -> None:
    plat = PlatformInfo(os_name="linux", arch="x64")
    arg_adb = _touch_exec(tmp_path / "arg" / "adb")
    cfg_adb = _touch_exec(tmp_path / "cfg" / "adb")
    env_adb = _touch_exec(tmp_path / "env" / "adb")
    paths = Paths.resolve(data_dir=tmp_path / "home", env={})
    bundled_adb = _touch_exec(paths.platform_tools_dir / "adb")
    sdk_root = tmp_path / "android_sdk"
    sdk_adb = _touch_exec(sdk_root / "platform-tools" / "adb")
    emu_adb = _touch_exec(tmp_path / "emu" / "adb")

    which_path = str(tmp_path / "sys" / "adb")

    # 1. arg wins over everything
    loc = locate_adb(
        adb_path=str(arg_adb),
        config_adb_path=str(cfg_adb),
        paths=paths,
        env={"MAACP_ADB": str(env_adb), "ANDROID_HOME": str(sdk_root)},
        emulator_candidates=[str(emu_adb)],
        platform_info=plat,
        which_fn=lambda _: which_path,
    )
    assert loc.source == "arg"
    assert loc.path == str(arg_adb)

    # 2. config wins over env/maacp_tools/PATH/sdk/emu
    loc = locate_adb(
        config_adb_path=str(cfg_adb),
        paths=paths,
        env={"MAACP_ADB": str(env_adb), "ANDROID_HOME": str(sdk_root)},
        emulator_candidates=[str(emu_adb)],
        platform_info=plat,
        which_fn=lambda _: which_path,
    )
    assert loc.source == "config"
    assert loc.path == str(cfg_adb)

    # 3. MAACP_ADB env wins over maacp_tools/PATH/sdk/emu
    loc = locate_adb(
        paths=paths,
        env={"MAACP_ADB": str(env_adb), "ANDROID_HOME": str(sdk_root)},
        emulator_candidates=[str(emu_adb)],
        platform_info=plat,
        which_fn=lambda _: which_path,
    )
    assert loc.source == "env"
    assert loc.path == str(env_adb)

    # 4. Built-in maacp_tools wins over PATH/sdk/emu
    loc = locate_adb(
        paths=paths,
        env={"ANDROID_HOME": str(sdk_root)},
        emulator_candidates=[str(emu_adb)],
        platform_info=plat,
        which_fn=lambda _: which_path,
    )
    assert loc.source == "maacp_tools"
    assert loc.path == str(bundled_adb)

    # 5. PATH wins when maacp_tools missing
    bundled_adb.unlink()
    loc = locate_adb(
        paths=paths,
        env={"ANDROID_HOME": str(sdk_root)},
        emulator_candidates=[str(emu_adb)],
        platform_info=plat,
        which_fn=lambda _: which_path,
    )
    assert loc.source == "PATH"
    assert loc.path == which_path

    # 6. ANDROID_HOME wins when PATH empty
    loc = locate_adb(
        paths=paths,
        env={"ANDROID_HOME": str(sdk_root)},
        emulator_candidates=[str(emu_adb)],
        platform_info=plat,
        which_fn=lambda _: None,
    )
    assert loc.source == "android_sdk"
    assert loc.path == str(sdk_adb)

    # 7. Emulator candidate fallback
    loc = locate_adb(
        paths=paths,
        env={},
        emulator_candidates=[str(emu_adb)],
        platform_info=plat,
        which_fn=lambda _: None,
    )
    assert loc.source == "emulator"
    assert loc.path == str(emu_adb)


def test_locate_adb_supports_paths_adb_binary_hook(tmp_path: Path) -> None:
    custom_bin = _touch_exec(tmp_path / "custom_bundled" / "adb")

    class _PathsWithAdbBinary:
        platform_tools_dir = tmp_path / "unused"

        def adb_binary(self) -> Path:
            return custom_bin

    loc = locate_adb(
        paths=_PathsWithAdbBinary(),  # type: ignore[arg-type]
        env={},
        platform_info=PlatformInfo(os_name="linux", arch="x64"),
        which_fn=lambda _: None,
    )
    assert loc.source == "maacp_tools"
    assert loc.path == str(custom_bin)


def test_locate_adb_not_found_and_arm64_hint(tmp_path: Path) -> None:
    paths = Paths.resolve(data_dir=tmp_path / "empty_home", env={})

    # Explicit invalid adb_path fails immediately
    with pytest.raises(MaacpError) as exc_explicit:
        locate_adb(
            adb_path=str(tmp_path / "missing_adb"),
            paths=paths,
            env={},
            platform_info=PlatformInfo(os_name="linux", arch="x64"),
            which_fn=lambda _: None,
        )
    assert exc_explicit.value.code == ErrorCode.ADB_NOT_FOUND

    # Linux arm64 hint mentions package manager
    with pytest.raises(MaacpError) as exc_arm:
        locate_adb(
            paths=paths,
            env={},
            platform_info=PlatformInfo(os_name="linux", arch="arm64"),
            which_fn=lambda _: None,
        )
    assert exc_arm.value.code == ErrorCode.ADB_NOT_FOUND
    assert exc_arm.value.hint is not None
    assert "arm64" in exc_arm.value.hint


# ---------------------------------------------------------------------------
# Subprocess exec tests (real async subprocess using sys.executable)
# ---------------------------------------------------------------------------


async def test_adb_exec_rejects_string_args() -> None:
    helper = AdbHelper(adb_path=sys.executable)
    with pytest.raises(TypeError):
        await helper.exec("devices -l")  # type: ignore[arg-type]


async def test_adb_exec_success_failure_and_timeout() -> None:
    helper = AdbHelper(adb_path=sys.executable)

    res = await helper.exec(["-c", "print('hello-adb')"], timeout_s=5.0)
    assert res.returncode == 0
    assert res.stdout.strip() == "hello-adb"

    with pytest.raises(MaacpError) as exc_fail:
        await helper.exec(
            ["-c", "import sys; sys.stderr.write('boom'); sys.exit(2)"],
            timeout_s=5.0,
        )
    assert exc_fail.value.code == ErrorCode.ADB_ERROR
    assert exc_fail.value.details is not None
    assert exc_fail.value.details["returncode"] == 2
    assert "boom" in exc_fail.value.details["stderr"]

    # Timeout cleans up subprocess cleanly and raises ADB_ERROR{timeout: True}
    with pytest.raises(MaacpError) as exc_timeout:
        await helper.exec(["-c", "import time; time.sleep(30)"], timeout_s=0.15)
    assert exc_timeout.value.code == ErrorCode.ADB_ERROR
    assert exc_timeout.value.details is not None
    assert exc_timeout.value.details["timeout"] is True


async def test_adb_exec_missing_binary() -> None:
    helper = AdbHelper(adb_path="/nonexistent/maacp-no-such-adb-bin")
    with pytest.raises(MaacpError) as exc_info:
        await helper.exec(["version"])
    assert exc_info.value.code == ErrorCode.ADB_NOT_FOUND


# ---------------------------------------------------------------------------
# Keycode mapping tests
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(("name", "expected"), list(KEY_NAME_MAP.items()))
def test_resolve_keycode_all_named_keys(name: str, expected: int) -> None:
    assert resolve_keycode(name) == str(expected)
    assert resolve_keycode(name.lower()) == str(expected)


def test_resolve_keycode_constants_and_numbers() -> None:
    assert resolve_keycode("KEYCODE_DPAD_CENTER") == "KEYCODE_DPAD_CENTER"
    assert resolve_keycode("keycode_media_play") == "KEYCODE_MEDIA_PLAY"
    assert resolve_keycode(0) == "0"
    assert resolve_keycode(400) == "400"
    assert resolve_keycode("66") == "66"

    for bad in (-1, 401, "-1", "401", "", "INVALID_KEY", "KEYCODE_", True):
        with pytest.raises(MaacpError) as exc_info:
            resolve_keycode(bad)
        assert exc_info.value.code == ErrorCode.SCHEMA_INVALID


# ---------------------------------------------------------------------------
# ASCII input_text escaping & ADBKeyBoard non-ASCII tests
# ---------------------------------------------------------------------------


def test_escape_adb_input_text_all_special_characters() -> None:
    # Verify every single special character in ARCHITECTURE.md §5.2
    expected_specials = r"""\'"()&<>;|*~`$?!#%"""
    assert set(expected_specials) == set(ADB_TEXT_ESCAPE_CHARS)

    for ch in expected_specials:
        assert escape_adb_input_text(ch) == "\\" + ch, f"failed for {ch!r}"

    # Space becomes %s WITHOUT backslash-escaping the % of %s
    assert escape_adb_input_text(" ") == "%s"
    assert escape_adb_input_text("a b") == "a%sb"
    assert escape_adb_input_text("100% ok") == r"100\%%sok"

    # Full combined string covering space + all 18 special chars + alphanumerics
    combined = "Az09 " + expected_specials
    escaped = escape_adb_input_text(combined)
    expected = "Az09%s" + "".join("\\" + ch for ch in expected_specials)
    assert escaped == expected


class _RecordingAdbHelper(AdbHelper):
    """Test double recording `exec` calls and returning scripted outputs."""

    def __init__(self, responses: list[AdbExecResult] | None = None) -> None:
        super().__init__(adb_path="/mock/adb")
        self.calls: list[list[str]] = []
        self._responses = list(responses or [])

    async def exec(
        self,
        args: list[str],
        *,
        timeout_s: float = 10.0,
        adb_path: str | None = None,
        check: bool = True,
    ) -> AdbExecResult:
        del timeout_s, adb_path, check
        self.calls.append(list(args))
        if self._responses:
            return self._responses.pop(0)
        return AdbExecResult(returncode=0, stdout="", stderr="", args=tuple(args))


async def test_input_text_ascii_escaping_newlines_and_chunking() -> None:
    rec = _RecordingAdbHelper()
    await rec.input_text("127.0.0.1:16384", "hello world\n50% $ok")
    assert rec.calls == [
        ["-s", "127.0.0.1:16384", "shell", "input", "text", "hello%sworld"],
        ["-s", "127.0.0.1:16384", "shell", "input", "keyevent", "66"],
        ["-s", "127.0.0.1:16384", "shell", "input", "text", r"50\%%s\$ok"],
    ]

    # Chunking > 500 chars splits into 2 input text calls
    rec_long = _RecordingAdbHelper()
    await rec_long.input_text("127.0.0.1:16384", "a" * 520)
    assert len(rec_long.calls) == 2
    assert rec_long.calls[0][-1] == "a" * 500
    assert rec_long.calls[1][-1] == "a" * 20

    # Non-printable ASCII control character rejected
    rec_ctrl = _RecordingAdbHelper()
    with pytest.raises(MaacpError) as exc_ctrl:
        await rec_ctrl.input_text("127.0.0.1:16384", "abc\x07def")
    assert exc_ctrl.value.code == ErrorCode.UNSUPPORTED_TEXT
    assert rec_ctrl.calls == []


async def test_input_text_non_ascii_with_adbkeyboard_active() -> None:
    rec = _RecordingAdbHelper(
        responses=[
            AdbExecResult(0, f"{ADB_KEYBOARD_IME}\n", "", ()),
            AdbExecResult(0, "Broadcasting: Intent { act=ADB_INPUT_B64 }\n", "", ()),
        ]
    )
    text = "明日方舟 1-7 固源岩"
    await rec.input_text("127.0.0.1:16384", text)

    expected_b64 = base64.b64encode(text.encode("utf-8")).decode("ascii")
    assert rec.calls == [
        ["-s", "127.0.0.1:16384", "shell", "settings", "get", "secure", "default_input_method"],
        [
            "-s",
            "127.0.0.1:16384",
            "shell",
            "am",
            "broadcast",
            "-a",
            "ADB_INPUT_B64",
            "--es",
            "msg",
            expected_b64,
        ],
    ]
    # Verify IME was never modified
    assert not any("ime" in call for call in rec.calls)


async def test_input_text_non_ascii_without_adbkeyboard_raises_and_never_switches_ime() -> None:
    rec = _RecordingAdbHelper(
        responses=[
            AdbExecResult(
                0,
                "com.google.android.inputmethod.latin/com.android.inputmethod.latin.LatinIME\n",
                "",
                (),
            )
        ]
    )
    with pytest.raises(MaacpError) as exc_info:
        await rec.input_text("127.0.0.1:16384", "你好世界")

    assert exc_info.value.code == ErrorCode.UNSUPPORTED_TEXT
    assert exc_info.value.details is not None
    assert exc_info.value.details["required_ime"] == ADB_KEYBOARD_IME
    assert exc_info.value.hint is not None
    assert "ADBKeyBoard" in exc_info.value.hint

    # Strictly only the read-only `settings get` was called; NO `ime set`, NO broadcast
    assert len(rec.calls) == 1
    assert rec.calls[0] == [
        "-s",
        "127.0.0.1:16384",
        "shell",
        "settings",
        "get",
        "secure",
        "default_input_method",
    ]


# ---------------------------------------------------------------------------
# swipe, key_event, wm_size, devices, version parsers
# ---------------------------------------------------------------------------


async def test_swipe_and_key_event_commands() -> None:
    rec = _RecordingAdbHelper()
    await rec.swipe("127.0.0.1:16384", 100, 200, 500, 200, 450)
    await rec.key_event("127.0.0.1:16384", "BACK")
    assert rec.calls == [
        ["-s", "127.0.0.1:16384", "shell", "input", "swipe", "100", "200", "500", "200", "450"],
        ["-s", "127.0.0.1:16384", "shell", "input", "keyevent", "4"],
    ]

    with pytest.raises(MaacpError) as exc_dur:
        await rec.swipe("127.0.0.1:16384", 0, 0, 100, 100, 49)
    assert exc_dur.value.code == ErrorCode.SCHEMA_INVALID


def test_parse_wm_size_output() -> None:
    assert parse_wm_size_output("Physical size: 1080x1920\n", landscape=True) == Size2D(1920, 1080)
    assert parse_wm_size_output("Physical size: 1080x1920\n", landscape=False) == Size2D(1080, 1920)
    assert parse_wm_size_output(
        "Physical size: 1080x1920\nOverride size: 720x1280\n",
        landscape=True,
    ) == Size2D(1280, 720)

    with pytest.raises(MaacpError) as exc_info:
        parse_wm_size_output("error: no devices/emulators found\n")
    assert exc_info.value.code == ErrorCode.ADB_ERROR


def test_parse_adb_devices_and_version_output() -> None:
    sample = (
        "* daemon not running; starting now at tcp:5037\n"
        "* daemon started successfully\n"
        "List of devices attached\n"
        "127.0.0.1:16384        device product:cancro model:MuMu device:x86_64 transport_id:1\n"
        "R58M123456A            device usb:1-2 product:starqltezh "
        "model:SM_G9600 device:starqltechn transport_id:2\n"
        "127.0.0.1:5555         offline transport_id:3\n"
        "192.168.1.99:5555      unauthorized transport_id:4\n"
    )
    entries = parse_adb_devices_output(sample)
    assert len(entries) == 4
    assert entries[0].address == "127.0.0.1:16384"
    assert entries[0].state == "device"
    assert entries[0].model == "MuMu"
    assert entries[0].product == "cancro"
    assert entries[1].usb == "1-2"
    assert entries[2].state == "offline"
    assert entries[3].state == "unauthorized"

    ver = parse_adb_version_output(
        "Android Debug Bridge version 1.0.41\n"
        "Version 35.0.2-12147458\n"
        "Installed as /usr/bin/adb\n"
    )
    assert ver == "1.0.41"


async def test_helper_wm_size_and_devices_async() -> None:
    rec = _RecordingAdbHelper(
        responses=[
            AdbExecResult(0, "Physical size: 1440x2560\n", "", ()),
            AdbExecResult(
                0,
                "List of devices attached\n127.0.0.1:16384 device model:MuMu transport_id:1\n",
                "",
                (),
            ),
        ]
    )
    size = await rec.wm_size("127.0.0.1:16384")
    assert size == Size2D(2560, 1440)
    devs = await rec.devices()
    assert len(devs) == 1
    assert devs[0].address == "127.0.0.1:16384"
    # Ensure kwargs type compatibility
    _: Any = devs[0]
