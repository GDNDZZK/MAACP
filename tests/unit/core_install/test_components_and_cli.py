# SPDX-License-Identifier: AGPL-3.0-only
"""Unit tests for core_pkg, activity, adb_tools, manager protocol, and CLI commands."""

from __future__ import annotations

import json
import zipfile
from datetime import timedelta
from pathlib import Path
from typing import Any

import httpx
import pytest
import respx
from click.testing import CliRunner

from maacp.cli import install_cmd
from maacp.config import Settings
from maacp.core.install.activity import (
    get_activity_status,
    update_activity_data,
)
from maacp.core.install.adb_tools import (
    LINUX_ARM64_ADB_HINT,
    install_adb_platform_tools,
)
from maacp.core.install.core_pkg import fetch_core_schemas, run_core_selftest
from maacp.core.install.github import GitHubClient
from maacp.core.install.manager import InstallManager
from maacp.core.install.platform import resolve_platform_spec
from maacp.daemon.services import InstallerProtocol
from maacp.errors import CliExitCode, ErrorCode, MaacpError
from maacp.paths import Paths
from maacp.util.atomic import atomic_write_json
from maacp.util.platform import format_iso_utc, utc_now


@respx.mock
async def test_fetch_core_schemas_upstream_and_vendored_fallback(tmp_path: Path) -> None:
    # 1. Upstream success
    respx.get(
        "https://raw.githubusercontent.com/MaaAssistantArknights/MaaAssistantArknights/"
        "v6.23.5/docs/maa-infra.schema.json"
    ).mock(return_value=httpx.Response(200, json={"$schema": "test-infra"}))
    respx.get(
        "https://raw.githubusercontent.com/MaaAssistantArknights/MaaAssistantArknights/"
        "v6.23.5/docs/maa_tasks_schema.json"
    ).mock(return_value=httpx.Response(200, json={"$schema": "test-tasks"}))

    async with GitHubClient() as gh:
        src = await fetch_core_schemas("v6.23.5", tmp_path / "s1", github_client=gh)
    assert src == "upstream"
    infra_doc = json.loads((tmp_path / "s1" / "maa-infra.schema.json").read_text())
    assert infra_doc["$schema"] == "test-infra"

    # 2. Upstream failure -> vendored fallback
    respx.get(
        "https://raw.githubusercontent.com/MaaAssistantArknights/MaaAssistantArknights/"
        "v9.9.9/docs/maa-infra.schema.json"
    ).mock(return_value=httpx.Response(404))
    respx.get(
        "https://raw.githubusercontent.com/MaaAssistantArknights/MaaAssistantArknights/"
        "v9.9.9/docs/maa_tasks_schema.json"
    ).mock(return_value=httpx.Response(500))

    async with GitHubClient() as gh:
        src_fb = await fetch_core_schemas("v9.9.9", tmp_path / "s2", github_client=gh)
    assert src_fb == "vendored"
    assert (tmp_path / "s2" / "maa-infra.schema.json").is_file()
    assert (tmp_path / "s2" / "maa_tasks_schema.json").is_file()


async def test_run_core_selftest_custom_and_subprocess_failure(tmp_path: Path) -> None:
    lib_dir = tmp_path / "lib"
    lib_dir.mkdir()

    # Passing async custom callback
    async def ok_cb(path: Path) -> str:
        assert path == lib_dir
        return "v6.23.5-mock"

    assert await run_core_selftest(lib_dir, selftest_cb=ok_cb) == "v6.23.5-mock"

    # Failing custom callback -> CORE_LOAD_FAILED
    def fail_cb(_path: Path) -> str:
        raise RuntimeError("missing libonnxruntime")

    with pytest.raises(MaacpError) as exc_info:
        await run_core_selftest(lib_dir, selftest_cb=fail_cb)
    assert exc_info.value.code == ErrorCode.CORE_LOAD_FAILED

    # Real subprocess check fails cleanly when libMaaCore is absent
    with pytest.raises(MaacpError) as sub_exc:
        await run_core_selftest(lib_dir)
    assert sub_exc.value.code == ErrorCode.CORE_LOAD_FAILED


@respx.mock
async def test_activity_etag_and_staleness(maacp_paths: Paths) -> None:
    stage_url = "https://api.maa.plus/StageActivityV2.json"
    tasks_url = "https://api.maa.plus/tasks.json"

    stage_calls = 0

    def _stage_handler(request: httpx.Request) -> httpx.Response:
        nonlocal stage_calls
        stage_calls += 1
        if request.headers.get("If-None-Match") == '"etag-stage-1"':
            return httpx.Response(304, headers={"ETag": '"etag-stage-1"'})
        return httpx.Response(
            200,
            json={"Official": {"sideStoryStage": []}},
            headers={"ETag": '"etag-stage-1"'},
        )

    respx.get(stage_url).mock(side_effect=_stage_handler)
    respx.get(tasks_url).mock(
        return_value=httpx.Response(200, json={"ActivityTask": {}}, headers={"ETag": '"etag-t1"'})
    )

    first = await update_activity_data(
        maacp_paths,
        stage_activity_url=stage_url,
        activity_tasks_url=tasks_url,
    )
    assert first.stage_activity.updated is True
    assert first.tasks.updated is True
    assert maacp_paths.stage_activity_json.is_file()
    assert maacp_paths.stage_activity_etag.read_text().strip() == '"etag-stage-1"'

    second = await update_activity_data(
        maacp_paths,
        stage_activity_url=stage_url,
        activity_tasks_url=tasks_url,
    )
    assert stage_calls == 2
    assert second.stage_activity.not_modified is True
    assert second.stage_activity.updated is False

    status = get_activity_status(maacp_paths)
    assert status["stale"] is False
    assert status["stage_activity_exists"] is True

    # Simulate stale (> 6h old)
    old_ts = format_iso_utc(utc_now() - timedelta(hours=7))
    atomic_write_json(
        maacp_paths.activity_dir / "meta.json",
        {"updated_at": old_ts, "checked_at": old_ts},
    )
    assert get_activity_status(maacp_paths)["stale"] is True


@respx.mock
async def test_adb_tools_linux_arm64_hint_and_linux_x64_install(maacp_paths: Paths) -> None:
    arm64_spec = resolve_platform_spec(os_name="Linux", arch="aarch64")
    arm64_res = await install_adb_platform_tools(maacp_paths, platform_spec=arm64_spec)
    assert not arm64_res.installed
    assert arm64_res.unsupported_platform
    assert arm64_res.hint == LINUX_ARM64_ADB_HINT
    assert "apt install adb" in (arm64_res.hint or "")

    # Linux x64 install from zip
    zip_path = maacp_paths.home / "fake-pt.zip"
    with zipfile.ZipFile(zip_path, "w") as zf:
        zf.writestr("platform-tools/adb", "#!/bin/sh\necho adb 1.0.41\n")

    x64_spec = resolve_platform_spec(os_name="Linux", arch="x86_64")
    respx.get("https://dl.local/platform-tools.zip").mock(
        return_value=httpx.Response(200, content=zip_path.read_bytes())
    )
    x64_res = await install_adb_platform_tools(
        maacp_paths,
        platform_spec=x64_spec,
        download_url="https://dl.local/platform-tools.zip",
    )
    assert x64_res.installed
    assert x64_res.adb_path is not None
    assert x64_res.adb_path.is_file()


def test_install_manager_satisfies_protocol_and_resource_load_order(
    test_settings: Settings,
    maacp_paths: Paths,
) -> None:
    manager = InstallManager(test_settings, maacp_paths)
    assert isinstance(manager, InstallerProtocol)

    # Set up Core + Resource overlay + Cache + Activity overlay + Global YoStarEN dir
    v_dir = maacp_paths.core_version_dir("v6.23.5")
    (v_dir / "lib").mkdir(parents=True)
    (v_dir / "lib" / manager.platform_spec.maacore_lib_name).write_bytes(b"fake")
    (v_dir / "resource").mkdir(parents=True)
    atomic_write_json(
        maacp_paths.core_current_json,
        {"tag": "v6.23.5", "path": "versions/v6.23.5", "source": "github"},
    )

    sha = "deadbeef1234"
    ov_dir = maacp_paths.resource_overlay_sha_dir(sha)
    (ov_dir / "resource" / "global" / "YoStarEN").mkdir(parents=True)
    (ov_dir / "cache").mkdir(parents=True)
    atomic_write_json(
        maacp_paths.resource_overlay_current_json,
        {"sha": sha, "last_updated": "2026-12-19 10:00:00"},
    )

    maacp_paths.activity_tasks_json.parent.mkdir(parents=True, exist_ok=True)
    maacp_paths.activity_tasks_json.write_text("{}", encoding="utf-8")

    # ARCHITECTURE §7.4 loading order
    dirs_cn = manager.resolve_resource_dirs(client_type="Official")
    assert dirs_cn == [v_dir, ov_dir, ov_dir / "cache", maacp_paths.activity_overlay_dir]

    dirs_en = manager.resolve_resource_dirs(client_type="YoStarEN")
    assert dirs_en == [
        v_dir,
        ov_dir,
        ov_dir / "cache",
        maacp_paths.activity_overlay_dir,
        ov_dir / "resource" / "global" / "YoStarEN",
    ]

    st = manager.status()
    assert st["installed"] is True
    assert st["version"] == "v6.23.5"
    assert st["resource_sha"] == sha


def test_cli_install_and_update_commands(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[tuple[str, dict[str, Any]]] = []

    class FakeManager:
        async def install(self, **kwargs: Any) -> dict[str, Any]:
            calls.append(("install", kwargs))
            return {
                "ok": True,
                "channel": kwargs.get("channel") or "stable",
                "source": kwargs.get("source") or "github",
                "installed": {
                    "core": {"tag": "v6.23.5", "path": "/tmp/core"},
                    "adb": {"installed": False, "hint": "sudo apt install adb"},
                },
            }

        async def update(self, **kwargs: Any) -> dict[str, Any]:
            calls.append(("update", kwargs))
            if kwargs.get("check_only"):
                return {
                    "ok": True,
                    "core": {"current": "v6.23.5", "latest": "v6.24.0", "update_available": True},
                    "resource": {
                        "current_sha": "aaa",
                        "latest_sha": "bbb",
                        "update_available": True,
                    },
                    "activity": {"updated_at": None, "stale": True},
                    "in_progress": None,
                }
            return {
                "ok": True,
                "component": kwargs.get("component"),
                "updated": {"core": {"tag": "v6.24.0"}},
            }

        async def rollback(self) -> dict[str, Any]:
            calls.append(("rollback", {}))
            return {"ok": True, "rolled_back": True, "from": "v6.24.0", "to": "v6.23.5"}

    monkeypatch.setattr(install_cmd, "create_install_manager", lambda _settings: FakeManager())
    runner = CliRunner()

    # install --core-only --with-adb --json
    r1 = runner.invoke(
        install_cmd.install_command,
        [
            "--channel",
            "beta",
            "--source",
            "github",
            "--with-adb",
            "--core-only",
            "--data-dir",
            str(tmp_path),
            "--json",
        ],
    )
    assert r1.exit_code == 0, r1.output
    data1 = json.loads(r1.output)
    assert data1["installed"]["core"]["tag"] == "v6.23.5"
    assert calls[-1][1]["core_only"] is True
    assert calls[-1][1]["with_adb"] is True

    # mutually exclusive --core-only --resource-only -> exit code 2
    r_bad = runner.invoke(install_cmd.install_command, ["--core-only", "--resource-only"])
    assert r_bad.exit_code == int(CliExitCode.USAGE)

    # update --check
    r2 = runner.invoke(
        install_cmd.update_command,
        ["--check", "--component", "core", "--data-dir", str(tmp_path)],
    )
    assert r2.exit_code == 0
    assert "v6.24.0" in r2.output
    assert calls[-1][1]["check_only"] is True

    # update --rollback
    r3 = runner.invoke(
        install_cmd.update_command,
        ["--rollback", "--data-dir", str(tmp_path)],
    )
    assert r3.exit_code == 0
    assert "v6.23.5" in r3.output

    # update --check --rollback -> exit code 2
    r_bad2 = runner.invoke(install_cmd.update_command, ["--check", "--rollback"])
    assert r_bad2.exit_code == int(CliExitCode.USAGE)

    # Network error maps to exit code 7
    class FailingManager:
        async def update(self, **kwargs: Any) -> dict[str, Any]:
            raise MaacpError(ErrorCode.NETWORK_ERROR, "connection refused")

    monkeypatch.setattr(install_cmd, "create_install_manager", lambda _settings: FailingManager())
    r_err = runner.invoke(install_cmd.update_command, ["--check", "--data-dir", str(tmp_path)])
    assert r_err.exit_code == int(CliExitCode.NETWORK_OR_UPSTREAM)
