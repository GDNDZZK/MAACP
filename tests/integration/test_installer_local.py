# SPDX-License-Identifier: AGPL-3.0-only
"""Local end-to-end integration tests for W5 installer using `pytest-httpserver`."""

from __future__ import annotations

import asyncio
import hashlib
import io
import json
import logging
import tarfile
import zipfile
from pathlib import Path
from typing import Any

import pytest
from pytest_httpserver import HTTPServer
from werkzeug.wrappers import Request, Response

from maacp.config import Settings
from maacp.core.install.download import CHECKSUM_MISMATCH, ChecksumMismatchError, download_file
from maacp.core.install.extract import ArchiveSecurityError
from maacp.core.install.github import MAA_CORE_REPO, MAA_RESOURCE_REPO
from maacp.core.install.manager import InstallManager
from maacp.core.install.platform import PlatformAssetSpec, resolve_platform_spec
from maacp.errors import ErrorCode, MaacpError
from maacp.paths import Paths


def _build_core_targz(tag: str, *, include_zip_slip: bool = False) -> bytes:
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tf:
        files: list[tuple[str, bytes]] = [
            ("lib/libMaaCore.so", f"FAKE_ELF_MAACORE_{tag}".encode()),
            ("lib/libMaaAdbControlUnit.so", f"FAKE_ADB_CTRL_{tag}".encode()),
            ("resource/tasks/tasks.json", json.dumps({"version": tag}).encode()),
            ("resource/config.json", json.dumps({"connection": {"General": {}}}).encode()),
            ("MAA-GUI", b"SKIPPED_GUI_BINARY"),
        ]
        if include_zip_slip:
            files.append(("../escaped_evil.txt", b"EVIL_CONTENT"))
        for name, data in files:
            info = tarfile.TarInfo(name=name)
            info.size = len(data)
            tf.addfile(info, io.BytesIO(data))
    return buf.getvalue()


def _build_core_zip(tag: str, *, include_zip_slip: bool = False) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("MaaCore.dll", f"FAKE_PE_MAACORE_{tag}".encode())
        zf.writestr("onnxruntime.dll", b"FAKE_ORT")
        zf.writestr("MAA.exe", b"SKIPPED_GUI_EXE")
        zf.writestr("resource/tasks/tasks.json", json.dumps({"version": tag}))
        if include_zip_slip:
            zf.writestr("../../pwned.dll", b"EVIL_DLL")
    return buf.getvalue()


def _build_resource_targz(sha: str, *, last_updated: str) -> bytes:
    buf = io.BytesIO()
    prefix = f"MaaResource-{sha}"
    with tarfile.open(fileobj=buf, mode="w:gz") as tf:
        files = [
            (
                f"{prefix}/resource/version.json",
                json.dumps(
                    {
                        "last_updated": last_updated,
                        "activity": {"name": "TestEvent"},
                        "gacha": {"pool": "Standard"},
                    }
                ).encode(),
            ),
            (f"{prefix}/resource/tasks/fight.json", b'{"Fight":{}}'),
            (f"{prefix}/cache/gui/StageActivityV2.json", b"{}"),
            (f"{prefix}/README.md", b"ignored"),
        ]
        for name, data in files:
            info = tarfile.TarInfo(name=name)
            info.size = len(data)
            tf.addfile(info, io.BytesIO(data))
    return buf.getvalue()


def _build_platform_tools_zip(exe_name: str = "adb") -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr(f"platform-tools/{exe_name}", b"#!/bin/sh\necho Android Debug Bridge\n")
        zf.writestr("platform-tools/NOTICE.txt", b"Apache-2.0")
    return buf.getvalue()


def _make_manager(
    httpserver: HTTPServer,
    maacp_home: Path,
    *,
    platform_spec: PlatformAssetSpec | None = None,
    cdk: str = "",
    running_instances_cb: Any = None,
    on_core_switched_cb: Any = None,
    selftest_cb: Any = None,
    adb_download_url: str | None = None,
) -> tuple[InstallManager, Paths]:
    base = httpserver.url_for("").rstrip("/")
    settings = Settings.load(
        data_dir=maacp_home,
        env={},
        cli_overrides={
            "core.github_api": f"{base}/github-api",
            "mirrorchyan.cdk": cdk,
        },
    )
    paths = settings.paths
    paths.ensure_base_dirs()

    async def _default_selftest(lib_dir: Path) -> str:
        libs = list(lib_dir.iterdir())
        assert libs, "Expected at least one shared library in lib_dir"
        return "v6.23.5-selftest"

    manager = InstallManager(
        settings=settings,
        paths=paths,
        platform_spec=platform_spec or resolve_platform_spec(os_name="Linux", arch="x86_64"),
        running_instances_cb=running_instances_cb,
        on_core_switched_cb=on_core_switched_cb,
        selftest_cb=selftest_cb if selftest_cb is not None else _default_selftest,
        github_codeload_base=f"{base}/codeload",
        github_raw_base=f"{base}/raw",
        mirrorchyan_api_base=f"{base}/mirrorchyan",
        stage_activity_url=f"{base}/activity/StageActivityV2.json",
        activity_tasks_url=f"{base}/activity/tasks.json",
        adb_download_url=adb_download_url or f"{base}/dl/platform-tools.zip",
    )
    return manager, paths


async def test_full_github_install_with_adb_and_etag_304(
    httpserver: HTTPServer,
    maacp_home: Path,
) -> None:
    tag = "v6.23.5"
    sha = "1111222233334444555566667777888899990000"
    core_bytes = _build_core_targz(tag)
    core_sha = hashlib.sha256(core_bytes).hexdigest()
    res_bytes = _build_resource_targz(sha, last_updated="2026-12-19 09:30:00")
    adb_bytes = _build_platform_tools_zip("adb")

    base = httpserver.url_for("").rstrip("/")
    httpserver.expect_request(f"/github-api/repos/{MAA_CORE_REPO}/releases/latest").respond_with_json(
        {
            "tag_name": tag,
            "name": tag,
            "prerelease": False,
            "draft": False,
            "assets": [
                {
                    "name": f"MAA-{tag}-linux-x86_64.tar.gz",
                    "browser_download_url": f"{base}/dl/core-{tag}.tar.gz",
                    "size": len(core_bytes),
                    "digest": f"sha256:{core_sha}",
                }
            ],
        }
    )
    httpserver.expect_request(f"/dl/core-{tag}.tar.gz").respond_with_data(
        core_bytes,
        content_type="application/gzip",
    )
    httpserver.expect_request(
        f"/raw/{MAA_CORE_REPO}/{tag}/docs/maa-infra.schema.json"
    ).respond_with_json({"$id": "infra", "type": "object"})
    httpserver.expect_request(
        f"/raw/{MAA_CORE_REPO}/{tag}/docs/maa_tasks_schema.json"
    ).respond_with_json({"$id": "tasks", "type": "object"})

    httpserver.expect_request(
        f"/github-api/repos/{MAA_RESOURCE_REPO}/commits/main"
    ).respond_with_json(
        {
            "sha": sha,
            "commit": {
                "message": "Update stages",
                "committer": {"date": "2026-12-19T09:30:00Z"},
            },
        }
    )
    httpserver.expect_request(f"/codeload/{MAA_RESOURCE_REPO}/tar.gz/{sha}").respond_with_data(
        res_bytes,
        content_type="application/gzip",
    )

    def _activity_handler(request: Request) -> Response:
        if request.headers.get("If-None-Match") == '"stage-etag-v1"':
            return Response(status=304, headers={"ETag": '"stage-etag-v1"'})
        return Response(
            json.dumps({"Official": {"sideStoryStage": [{"Name": "TestEvent"}]}}),
            status=200,
            content_type="application/json",
            headers={"ETag": '"stage-etag-v1"'},
        )

    httpserver.expect_request("/activity/StageActivityV2.json").respond_with_handler(
        _activity_handler
    )
    httpserver.expect_request("/activity/tasks.json").respond_with_json(
        {"EventTask": {"action": "Click"}},
        headers={"ETag": '"tasks-etag-v1"'},
    )
    httpserver.expect_request("/dl/platform-tools.zip").respond_with_data(
        adb_bytes,
        content_type="application/zip",
    )

    switched_calls: list[bool] = []
    manager, paths = _make_manager(
        httpserver,
        maacp_home,
        on_core_switched_cb=lambda restart: switched_calls.append(restart),
    )

    summary = await manager.install(channel="stable", source="github", with_adb=True)
    assert summary["ok"] is True
    assert summary["installed"]["core"]["tag"] == tag
    assert summary["installed"]["core"]["schemas_source"] == "upstream"
    assert summary["installed"]["resource"]["sha"] == sha
    assert summary["installed"]["adb"]["installed"] is True
    assert switched_calls == [False]

    # Verify extracted filesystem layout
    v_dir = paths.core_version_dir(tag)
    assert (v_dir / "lib" / "libMaaCore.so").is_file()
    assert not (v_dir / "MAA-GUI").exists()
    assert (v_dir / "resource" / "tasks" / "tasks.json").is_file()
    assert (v_dir / "schemas" / "maa-infra.schema.json").is_file()
    assert (paths.resource_overlay_sha_dir(sha) / "resource" / "version.json").is_file()
    cache_stage = paths.resource_overlay_sha_dir(sha) / "cache" / "gui" / "StageActivityV2.json"
    assert cache_stage.is_file()
    assert paths.stage_activity_json.is_file()
    assert paths.activity_tasks_json.is_file()
    assert (paths.platform_tools_dir / "adb").is_file()

    # Second activity update hits 304 Not Modified via If-None-Match
    act_res = await manager.update(component="activity", check_only=False, wait=True)
    assert act_res["updated"]["activity"]["stage_activity_updated"] is False

    # check_updates reports already up-to-date
    check = await manager.check_updates(component="all")
    assert check["core"]["current"] == tag
    assert check["core"]["update_available"] is False
    assert check["resource"]["current_sha"] == sha
    assert check["resource"]["update_available"] is False
    assert check["activity"]["stale"] is False


async def test_mirrorchyan_windows_zip_install_and_secret_redaction(
    httpserver: HTTPServer,
    maacp_home: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    secret_cdk = "SECRET_MIRRORCHYAN_CDK_LOCAL_TEST"
    tag = "v6.24.0"
    zip_bytes = _build_core_zip(tag)
    zip_sha = hashlib.sha256(zip_bytes).hexdigest()
    base = httpserver.url_for("").rstrip("/")

    def _mc_handler(request: Request) -> Response:
        assert request.args.get("cdk") == secret_cdk
        assert request.args.get("os") == "win"
        assert request.args.get("arch") == "x64"
        return Response(
            json.dumps(
                {
                    "code": 0,
                    "msg": "ok",
                    "data": {
                        "version_name": tag,
                        "url": f"{base}/mc-dl/MAA-{tag}-win-x64.zip",
                        "sha256": zip_sha,
                        "filesize": len(zip_bytes),
                    },
                }
            ),
            status=200,
            content_type="application/json",
        )

    httpserver.expect_request("/mirrorchyan/resources/MAA/latest").respond_with_handler(_mc_handler)
    httpserver.expect_request(f"/mc-dl/MAA-{tag}-win-x64.zip").respond_with_data(
        zip_bytes,
        content_type="application/zip",
    )

    win_spec = resolve_platform_spec(os_name="Windows", arch="x64")
    manager, paths = _make_manager(
        httpserver,
        maacp_home,
        platform_spec=win_spec,
        cdk=secret_cdk,
    )

    with caplog.at_level(logging.DEBUG, logger="maacp.installer"):
        res = await manager.install(source="mirrorchyan", core_only=True)

    assert res["installed"]["core"]["tag"] == tag
    assert res["installed"]["core"]["schemas_source"] == "vendored"
    v_dir = paths.core_version_dir(tag)
    assert (v_dir / "lib" / "MaaCore.dll").is_file()
    assert not (v_dir / "MAA.exe").exists()
    assert not (v_dir / "lib" / "MAA.exe").exists()

    maacp_records = [r for r in caplog.records if r.name.startswith("maacp")]
    assert maacp_records
    for record in caplog.records:
        if record.name == "werkzeug":
            continue
        assert secret_cdk not in record.getMessage()

async def test_range_resume_and_checksum_mismatch_over_httpserver(
    httpserver: HTTPServer,
    tmp_path: Path,
) -> None:
    payload = b"CHUNKED_BINARY_PAYLOAD_" * 200
    expected_sha = hashlib.sha256(payload).hexdigest()

    def _range_handler(request: Request) -> Response:
        range_hdr = request.headers.get("Range")
        if range_hdr and range_hdr.startswith("bytes="):
            start = int(range_hdr.split("=")[1].split("-")[0])
            chunk = payload[start:]
            return Response(
                chunk,
                status=206,
                headers={
                    "Content-Length": str(len(chunk)),
                    "Content-Range": f"bytes {start}-{len(payload) - 1}/{len(payload)}",
                },
            )
        return Response(payload, status=200, headers={"Content-Length": str(len(payload))})

    httpserver.expect_request("/files/artifact.tar.gz").respond_with_handler(_range_handler)
    url = httpserver.url_for("/files/artifact.tar.gz")

    # Seed partial .part file to exercise real Range: bytes=500-
    dest = tmp_path / "artifact.tar.gz"
    part = tmp_path / "artifact.tar.gz.part"
    part.write_bytes(payload[:500])

    dl = await download_file(url, dest, expected_sha256=expected_sha, resume=True)
    assert dl.resumed is True
    assert dl.sha256 == expected_sha
    assert dest.read_bytes() == payload

    # Now test SHA-256 mismatch -> deletes .part and raises ChecksumMismatchError
    dest_bad = tmp_path / "bad.tar.gz"
    part_bad = tmp_path / "bad.tar.gz.part"
    with pytest.raises(ChecksumMismatchError) as exc_info:
        await download_file(url, dest_bad, expected_sha256="f" * 64)
    assert CHECKSUM_MISMATCH in exc_info.value.message
    assert not dest_bad.exists()
    assert not part_bad.exists()


async def test_zip_slip_blocked_over_httpserver_preserves_current(
    httpserver: HTTPServer,
    maacp_home: Path,
) -> None:
    evil_bytes = _build_core_targz("v6.99.0", include_zip_slip=True)
    evil_sha = hashlib.sha256(evil_bytes).hexdigest()
    base = httpserver.url_for("").rstrip("/")

    httpserver.expect_request(f"/github-api/repos/{MAA_CORE_REPO}/releases/latest").respond_with_json(
        {
            "tag_name": "v6.99.0",
            "assets": [
                {
                    "name": "MAA-v6.99.0-linux-x86_64.tar.gz",
                    "browser_download_url": f"{base}/dl/evil.tar.gz",
                    "size": len(evil_bytes),
                    "digest": f"sha256:{evil_sha}",
                }
            ],
        }
    )
    httpserver.expect_request("/dl/evil.tar.gz").respond_with_data(evil_bytes)

    manager, paths = _make_manager(httpserver, maacp_home)
    with pytest.raises(ArchiveSecurityError) as exc_info:
        await manager.install(core_only=True)
    assert exc_info.value.code == ErrorCode.VALIDATION_REJECTED
    assert not paths.core_current_json.exists()
    assert not (paths.core_dir / "escaped_evil.txt").exists()
    assert not (paths.core_staging_dir / "escaped_evil.txt").exists()


async def test_version_retention_rollback_selftest_failure_and_update_blocked(
    httpserver: HTTPServer,
    maacp_home: Path,
) -> None:
    base = httpserver.url_for("").rstrip("/")
    current_release_tag = {"tag": "v6.21.0"}
    archives: dict[str, tuple[bytes, str]] = {}
    for tag in ("v6.21.0", "v6.22.0", "v6.23.0", "v6.24.0"):
        data = _build_core_targz(tag)
        archives[tag] = (data, hashlib.sha256(data).hexdigest())
        httpserver.expect_request(f"/dl/core-{tag}.tar.gz").respond_with_data(data)

    def _latest_handler(_req: Request) -> Response:
        tag = current_release_tag["tag"]
        data, sha = archives[tag]
        return Response(
            json.dumps(
                {
                    "tag_name": tag,
                    "assets": [
                        {
                            "name": f"MAA-{tag}-linux-x86_64.tar.gz",
                            "browser_download_url": f"{base}/dl/core-{tag}.tar.gz",
                            "size": len(data),
                            "digest": f"sha256:{sha}",
                        }
                    ],
                }
            ),
            status=200,
            content_type="application/json",
        )

    httpserver.expect_request(
        f"/github-api/repos/{MAA_CORE_REPO}/releases/latest"
    ).respond_with_handler(_latest_handler)

    running_state: list[str] = []
    selftest_should_fail = {"fail": False}

    async def _selftest(lib_dir: Path) -> str:
        if selftest_should_fail["fail"]:
            raise RuntimeError("simulated GLIBC mismatch")
        assert (lib_dir / "libMaaCore.so").is_file()
        return current_release_tag["tag"]

    manager, paths = _make_manager(
        httpserver,
        maacp_home,
        running_instances_cb=lambda: list(running_state),
        selftest_cb=_selftest,
    )

    # Install v6.21.0 -> v6.22.0 -> v6.23.0
    for tag in ("v6.21.0", "v6.22.0", "v6.23.0"):
        current_release_tag["tag"] = tag
        await manager.update(component="core", check_only=False, wait=True)

    # Only the 2 most recent versions are kept (v6.23.0 current, v6.22.0 previous; v6.21.0 pruned)
    remaining = sorted(p.name for p in paths.core_versions_dir.iterdir() if p.is_dir())
    assert remaining == ["v6.22.0", "v6.23.0"]
    assert manager.status()["version"] == "v6.23.0"
    assert manager.status()["previous_version"] == "v6.22.0"

    # Self-test failure on v6.24.0 keeps v6.23.0 intact
    current_release_tag["tag"] = "v6.24.0"
    selftest_should_fail["fail"] = True
    with pytest.raises(MaacpError) as st_exc:
        await manager.update(component="core", check_only=False, wait=True)
    assert st_exc.value.code == ErrorCode.CORE_LOAD_FAILED
    assert manager.status()["version"] == "v6.23.0"
    assert not paths.core_version_dir("v6.24.0").exists()
    selftest_should_fail["fail"] = False

    # UPDATE_BLOCKED when an instance is Running
    running_state.append("mumu-16384")
    with pytest.raises(MaacpError) as blk_exc:
        await manager.update(component="core", check_only=False, wait=True)
    assert blk_exc.value.code == ErrorCode.UPDATE_BLOCKED
    assert blk_exc.value.details == {"running": ["mumu-16384"]}

    with pytest.raises(MaacpError) as blk_rb:
        await manager.rollback()
    assert blk_rb.value.code == ErrorCode.UPDATE_BLOCKED

    # check_only=True is NOT blocked while Running
    chk = await manager.check_updates(component="core")
    assert chk["core"]["latest"] == "v6.24.0"
    assert chk["core"]["update_available"] is True

    # Clear running instances -> rollback v6.23.0 -> v6.22.0 -> v6.23.0
    running_state.clear()
    rb1 = await manager.rollback()
    assert rb1["from"] == "v6.23.0"
    assert rb1["to"] == "v6.22.0"
    assert manager.status()["version"] == "v6.22.0"

    rb2 = await manager.rollback()
    assert rb2["from"] == "v6.22.0"
    assert rb2["to"] == "v6.23.0"
    assert manager.status()["version"] == "v6.23.0"


async def test_background_start_update_in_progress_and_concurrency_guard(
    httpserver: HTTPServer,
    maacp_home: Path,
) -> None:
    tag = "v6.25.0"
    core_bytes = _build_core_targz(tag)
    core_sha = hashlib.sha256(core_bytes).hexdigest()
    base = httpserver.url_for("").rstrip("/")

    httpserver.expect_request(f"/github-api/repos/{MAA_CORE_REPO}/releases/latest").respond_with_json(
        {
            "tag_name": tag,
            "assets": [
                {
                    "name": f"MAA-{tag}-linux-x86_64.tar.gz",
                    "browser_download_url": f"{base}/dl/core-{tag}.tar.gz",
                    "size": len(core_bytes),
                    "digest": f"sha256:{core_sha}",
                }
            ],
        }
    )
    httpserver.expect_request(f"/dl/core-{tag}.tar.gz").respond_with_data(core_bytes)

    gate = asyncio.Event()
    entered_selftest = asyncio.Event()

    async def _gated_selftest(_lib_dir: Path) -> str:
        entered_selftest.set()
        await gate.wait()
        return tag

    manager, _ = _make_manager(httpserver, maacp_home, selftest_cb=_gated_selftest)

    started = await manager.start_update(component="core")
    assert started["ok"] is True
    assert started["started"] is True
    op_id = started["op_id"]

    await asyncio.wait_for(entered_selftest.wait(), timeout=10.0)

    # Polling in_progress shows active phase="selftest"
    in_prog = manager.in_progress
    assert in_prog is not None
    assert in_prog["op_id"] == op_id
    assert in_prog["phase"] == "selftest"

    # Second concurrent start_update returns existing in_progress instead of starting duplicate
    dup = await manager.start_update(component="core")
    assert dup["ok"] is True
    assert dup["started"] is False
    assert dup["already_in_progress"] is True
    assert dup["op_id"] == op_id

    # Release gate and await completion
    gate.set()
    final_res = await manager.wait_for_current_update()
    assert final_res is not None
    assert final_res["updated"]["core"]["tag"] == tag
    assert manager.in_progress is None
    assert manager.status()["version"] == tag
