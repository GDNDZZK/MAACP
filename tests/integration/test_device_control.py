# SPDX-License-Identifier: AGPL-3.0-only
"""Integration tests for InstanceManager.device_control via real worker + fake ADB."""

from __future__ import annotations

import json
import os
import stat
import sys
from pathlib import Path

import pytest

from maacp.config import Settings
from maacp.errors import ErrorCode, MaacpError
from maacp.instance.adb import ADB_KEYBOARD_IME
from maacp.instance.manager import InstanceManager
from maacp.paths import Paths


def _create_fake_adb(
    tmp_path: Path,
    *,
    ime: str = ADB_KEYBOARD_IME,
) -> tuple[Path, Path]:
    """Create a real executable fake `adb` shim recording every invocation to JSONL."""
    log_file = tmp_path / "fake_adb_calls.jsonl"
    script_py = tmp_path / "fake_adb_impl.py"
    script_py.write_text(
        f"""\
import json
import sys
from pathlib import Path

args = sys.argv[1:]
with Path({str(log_file)!r}).open("a", encoding="utf-8") as fh:
    fh.write(json.dumps(args) + "\\n")

if args[:1] == ["version"]:
    print("Android Debug Bridge version 1.0.41")
    sys.exit(0)

if args[:2] == ["devices", "-l"]:
    print("List of devices attached")
    print("127.0.0.1:16384 device product:mumu model:MuMu device:mumu")
    sys.exit(0)

if "settings" in args and "default_input_method" in args:
    print({ime!r})
    sys.exit(0)

if "wm" in args and "size" in args:
    print("Physical size: 1280x720")
    sys.exit(0)

sys.exit(0)
""",
        encoding="utf-8",
    )

    if sys.platform == "win32":
        wrapper = tmp_path / "fake_adb.cmd"
        wrapper.write_text(
            f'@echo off\r\n"{sys.executable}" "{script_py}" %*\r\n',
            encoding="utf-8",
        )
        return wrapper, log_file

    wrapper = tmp_path / "fake_adb"
    wrapper.write_text(
        f'#!/bin/sh\nexec "{sys.executable}" "{script_py}" "$@"\n',
        encoding="utf-8",
    )
    wrapper.chmod(wrapper.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
    return wrapper, log_file


def _read_adb_calls(log_file: Path) -> list[list[str]]:
    if not log_file.is_file():
        return []
    return [
        json.loads(line)
        for line in log_file.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]


async def test_device_control_multiline_dsl_via_real_worker_and_fake_adb(
    test_settings: Settings,
    maacp_paths: Paths,
    tmp_path: Path,
) -> None:
    fake_adb, adb_log = _create_fake_adb(tmp_path)
    manager = InstanceManager(
        test_settings,
        maacp_paths,
        backend="fake:default",
        enable_heartbeat=False,
    )
    try:
        conn = await manager.connect(
            "127.0.0.1:16384",
            instance_id="ctrl-1",
            adb_path=str(fake_adb),
        )
        assert conn["ok"] is True

        dsl = """
# Establish 640x360 screenshot coordinate space, then run mixed Core + ADB ops
screenshot 640
click 320 180
swipe 100 180 500 180 250
key BACK
type "hello world"
wait 20
back_to_home
"""
        res = await manager.device_control(
            "ctrl-1",
            dsl,
            coord_space="screenshot",
            screenshot_after=True,
            max_side=640,
            image_format="jpeg",
        )

        assert res["ok"] is True
        assert res["executed"] == 8  # 7 DSL lines + screenshot_after
        assert "failed_at" not in res
        assert len(res["log_lines"]) == 8
        assert all(line.startswith("✓ ") for line in res["log_lines"])

        # Two screenshots returned (explicit + screenshot_after), both fresh (cached=False).
        assert len(res["frames"]) == 2
        assert len(res["images"]) == 2
        for idx, frame in enumerate(res["frames"]):
            assert frame["index"] == idx
            assert frame["w"] == 640
            assert frame["h"] == 360
            assert frame["core_w"] == 1280
            assert frame["core_h"] == 720
            assert frame["device_w"] == 1280
            assert frame["device_h"] == 720
            assert frame["cached"] is False
            assert frame["resource_uri"] == "maa://instance/ctrl-1/screenshot"
            img_bytes, mime = res["images"][idx]
            assert mime == "image/jpeg"
            assert img_bytes[:2] == b"\xff\xd8"  # JPEG SOI header

        # Verify exact fake ADB commands executed (swipe scaled from 640x360 -> 1280x720).
        adb_calls = _read_adb_calls(adb_log)
        assert [
            "-s",
            "127.0.0.1:16384",
            "shell",
            "input",
            "swipe",
            "200",
            "360",
            "1000",
            "360",
            "250",
        ] in adb_calls
        assert [
            "-s",
            "127.0.0.1:16384",
            "shell",
            "input",
            "keyevent",
            "4",
        ] in adb_calls
        assert [
            "-s",
            "127.0.0.1:16384",
            "shell",
            "input",
            "text",
            "hello%sworld",
        ] in adb_calls

        # get_latest_screenshot returns the latest encoded frame bytes + mime.
        latest_bytes, latest_mime = await manager.get_latest_screenshot("ctrl-1")
        assert latest_mime == "image/jpeg"
        assert latest_bytes == res["images"][-1][0]
        assert manager.get("ctrl-1").last_frame is not None
        assert manager.get("ctrl-1").last_frame.w == 640  # type: ignore[union-attr]
    finally:
        await manager.shutdown_all()


async def test_device_control_running_rejects_write_batch_and_allows_cached_screenshot(
    test_settings: Settings,
    maacp_paths: Paths,
    tmp_path: Path,
) -> None:
    fake_adb, adb_log = _create_fake_adb(tmp_path)
    manager = InstanceManager(
        test_settings,
        maacp_paths,
        backend="fake:default",
        enable_heartbeat=False,
    )
    try:
        await manager.connect(
            "127.0.0.1:16384",
            instance_id="ctrl-run",
            adb_path=str(fake_adb),
        )
        await manager.begin_run("ctrl-run", run_id="run_busy_42", task_type="Fight")

        # 1. Mixed batch with a write command is rejected ATOMICALLY (0 commands executed).
        with pytest.raises(MaacpError) as busy_exc:
            await manager.device_control(
                "ctrl-run",
                "screenshot\nkey BACK\nclick 100 100",
            )
        assert busy_exc.value.code == ErrorCode.BUSY
        assert busy_exc.value.details is not None
        assert busy_exc.value.details["run_id"] == "run_busy_42"
        assert _read_adb_calls(adb_log) == []
        assert manager.get("ctrl-run").last_frame is None

        # 2. Read-only batch (`wait` + `screenshot`) succeeds and returns cached=True frame.
        ro_res = await manager.device_control(
            "ctrl-run",
            "wait 10\nscreenshot 800",
            image_format="png",
        )
        assert ro_res["ok"] is True
        assert ro_res["executed"] == 2
        assert len(ro_res["frames"]) == 1
        assert ro_res["frames"][0]["cached"] is True
        assert ro_res["frames"][0]["w"] == 800
        assert ro_res["frames"][0]["h"] == 450
        img_bytes, mime = ro_res["images"][0]
        assert mime == "image/png"
        assert img_bytes.startswith(b"\x89PNG\r\n\x1a\n")
        assert manager.get("ctrl-run").last_frame is not None
        assert manager.get("ctrl-run").last_frame.cached is True  # type: ignore[union-attr]
    finally:
        await manager.shutdown_all()


async def test_device_control_partial_failure_stops_and_preserves_prior_frames(
    test_settings: Settings,
    maacp_paths: Paths,
    tmp_path: Path,
) -> None:
    # Configure fake ADB with a non-ADBKeyBoard IME so Chinese `type` raises UNSUPPORTED_TEXT.
    fake_adb, adb_log = _create_fake_adb(
        tmp_path,
        ime="com.google.android.inputmethod.latin/.LatinIME",
    )
    manager = InstanceManager(
        test_settings,
        maacp_paths,
        backend="fake:default",
        enable_heartbeat=False,
    )
    try:
        await manager.connect(
            "127.0.0.1:16384",
            instance_id="ctrl-partial",
            adb_path=str(fake_adb),
        )

        dsl = 'screenshot\nkey HOME\ntype "你好世界"\nkey BACK'
        res = await manager.device_control("ctrl-partial", dsl)

        assert res["ok"] is False
        assert res["executed"] == 2
        assert res["failed_at"]["line"] == 3
        assert res["failed_at"]["code"] == ErrorCode.UNSUPPORTED_TEXT.value
        assert len(res["frames"]) == 1
        assert len(res["images"]) == 1
        assert res["log_lines"][0] == "✓ screenshot"
        assert res["log_lines"][1] == "✓ key HOME"
        assert res["log_lines"][2].startswith('✗ type "你好世界": UNSUPPORTED_TEXT')
        assert res["result"].to_tool_result().is_error is True

        # Trailing `key BACK` (keycode 4) must NOT have executed after the failure on line 3.
        adb_calls = _read_adb_calls(adb_log)
        assert ["-s", "127.0.0.1:16384", "shell", "input", "keyevent", "3"] in adb_calls
        assert ["-s", "127.0.0.1:16384", "shell", "input", "keyevent", "4"] not in adb_calls
    finally:
        await manager.shutdown_all()


async def test_device_control_syntax_and_disconnected_errors(
    test_settings: Settings,
    maacp_paths: Paths,
    tmp_path: Path,
) -> None:
    fake_adb, adb_log = _create_fake_adb(tmp_path)
    manager = InstanceManager(
        test_settings,
        maacp_paths,
        backend="fake:default",
        enable_heartbeat=False,
    )
    try:
        await manager.connect(
            "127.0.0.1:16384",
            instance_id="ctrl-err",
            adb_path=str(fake_adb),
        )

        # Syntax error on line 2 rejects entire batch before executing line 1.
        with pytest.raises(MaacpError) as syn_exc:
            await manager.device_control("ctrl-err", "key HOME\nbogus_cmd 123")
        assert syn_exc.value.code == ErrorCode.SCHEMA_INVALID
        assert syn_exc.value.details is not None
        assert syn_exc.value.details["line"] == 2
        assert _read_adb_calls(adb_log) == []

        # Disconnected instance returns NOT_CONNECTED.
        await manager.disconnect("ctrl-err", forget=False)
        with pytest.raises(MaacpError) as disc_exc:
            await manager.device_control("ctrl-err", "screenshot")
        assert disc_exc.value.code == ErrorCode.NOT_CONNECTED

        # Verify env var MAACP_CORE_BACKEND can also enable FakeBackend automatically.
        old_env = os.environ.get("MAACP_CORE_BACKEND")
        os.environ["MAACP_CORE_BACKEND"] = "fake:default"
        try:
            env_manager = InstanceManager(test_settings, maacp_paths, enable_heartbeat=False)
            try:
                env_conn = await env_manager.connect(
                    "127.0.0.1:16384",
                    instance_id="env-fake",
                    adb_path=str(fake_adb),
                )
                assert env_conn["ok"] is True
                assert "fake" in str(env_conn["core_version"])
            finally:
                await env_manager.shutdown_all()
        finally:
            if old_env is None:
                os.environ.pop("MAACP_CORE_BACKEND", None)
            else:
                os.environ["MAACP_CORE_BACKEND"] = old_env
    finally:
        await manager.shutdown_all()
