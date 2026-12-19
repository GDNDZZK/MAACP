# SPDX-License-Identifier: AGPL-3.0-only
"""Unit tests for `maacp.core.install.download` and `maacp.core.install.extract`."""

from __future__ import annotations

import asyncio
import hashlib
import io
import stat
import subprocess
import tarfile
import time
import zipfile
from pathlib import Path

import httpx
import pytest
import respx

from maacp.core.install.download import (
    CHECKSUM_MISMATCH,
    ChecksumMismatchError,
    compute_file_sha256,
    download_file,
)
from maacp.core.install.extract import (
    ArchiveSecurityError,
    clear_macos_quarantine,
    codesign_macos_libs,
    extract_archive,
    extract_core_archive,
)
from maacp.core.install.platform import resolve_platform_spec
from maacp.errors import ErrorCode


@respx.mock
async def test_download_streaming_and_progress(tmp_path: Path) -> None:
    payload = b"MAA-CORE-BINARY-DATA" * 100
    expected_sha = hashlib.sha256(payload).hexdigest()
    respx.get("https://files.example/core.bin").mock(
        return_value=httpx.Response(
            200,
            content=payload,
            headers={"Content-Length": str(len(payload)), "ETag": '"v1"'},
        )
    )

    events: list[tuple[int, int | None]] = []

    def on_progress(done: int, total: int | None) -> None:
        events.append((done, total))

    dest = tmp_path / "core.bin"
    result = await download_file(
        "https://files.example/core.bin",
        dest,
        expected_sha256=expected_sha,
        chunk_size=128,
        progress_cb=on_progress,
    )
    assert result.path == dest
    assert dest.read_bytes() == payload
    assert result.sha256 == expected_sha
    assert result.bytes_downloaded == len(payload)
    assert not result.resumed
    assert result.etag == '"v1"'
    assert events[-1] == (len(payload), len(payload))
    assert not dest.with_name("core.bin.part").exists()


@respx.mock
async def test_download_range_resume(tmp_path: Path) -> None:
    payload = b"0123456789ABCDEFGHIJKLMNOPQRSTUVWXYZ"
    expected_sha = hashlib.sha256(payload).hexdigest()
    dest = tmp_path / "resumed.bin"
    part = tmp_path / "resumed.bin.part"
    part.write_bytes(payload[:10])

    def _range_handler(request: httpx.Request) -> httpx.Response:
        assert request.headers.get("Range") == "bytes=10-"
        rest = payload[10:]
        return httpx.Response(
            206,
            content=rest,
            headers={
                "Content-Length": str(len(rest)),
                "Content-Range": f"bytes 10-{len(payload) - 1}/{len(payload)}",
            },
        )

    respx.get("https://files.example/resumed.bin").mock(side_effect=_range_handler)
    res = await download_file(
        "https://files.example/resumed.bin",
        dest,
        expected_sha256=expected_sha,
        resume=True,
    )
    assert res.resumed
    assert dest.read_bytes() == payload
    assert compute_file_sha256(dest) == expected_sha


@respx.mock
async def test_download_checksum_mismatch_deletes_part_file(tmp_path: Path) -> None:
    payload = b"corrupted payload"
    respx.get("https://files.example/bad.bin").mock(
        return_value=httpx.Response(200, content=payload)
    )
    dest = tmp_path / "bad.bin"
    part = tmp_path / "bad.bin.part"

    with pytest.raises(ChecksumMismatchError) as exc_info:
        await download_file(
            "https://files.example/bad.bin",
            dest,
            expected_sha256="0" * 64,
        )

    err = exc_info.value
    assert err.code == ErrorCode.UPSTREAM_ERROR
    assert CHECKSUM_MISMATCH in err.message
    assert err.details is not None
    assert err.details["reason"] == CHECKSUM_MISMATCH
    assert not dest.exists()
    assert not part.exists()


@respx.mock
async def test_download_416_stale_part_restarts_cleanly(tmp_path: Path) -> None:
    payload = b"fresh-content-after-416"
    expected_sha = hashlib.sha256(payload).hexdigest()
    dest = tmp_path / "retry.bin"
    part = tmp_path / "retry.bin.part"
    part.write_bytes(b"oversized-stale-partial-data-longer-than-file")

    calls = 0

    def _handler(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        if "Range" in request.headers:
            return httpx.Response(416)
        return httpx.Response(200, content=payload)

    respx.get("https://files.example/retry.bin").mock(side_effect=_handler)
    res = await download_file(
        "https://files.example/retry.bin",
        dest,
        expected_sha256=expected_sha,
    )
    assert calls == 2
    assert not res.resumed
    assert dest.read_bytes() == payload


def test_extract_core_tar_gz_selective_and_safe_symlink(tmp_path: Path) -> None:
    archive = tmp_path / "MAA-v6.23.5-linux-x86_64.tar.gz"
    with tarfile.open(archive, "w:gz") as tf:
        for name, data in [
            ("lib/libMaaCore.so", b"ELF_CORE"),
            ("lib/libonnxruntime.so.1.18", b"ELF_ORT"),
            ("resource/tasks/tasks.json", b'{"Fight":{}}'),
            ("MAA.exe", b"SHOULD_BE_SKIPPED"),
            ("README.txt", b"SKIP"),
        ]:
            info = tarfile.TarInfo(name=name)
            info.size = len(data)
            tf.addfile(info, io.BytesIO(data))

        # Safe relative symlink within lib/
        sym = tarfile.TarInfo(name="lib/libonnxruntime.so")
        sym.type = tarfile.SYMTYPE
        sym.linkname = "libonnxruntime.so.1.18"
        tf.addfile(sym)

    target = tmp_path / "out"
    spec = resolve_platform_spec(os_name="Linux", arch="x86_64")
    res = extract_core_archive(archive, target, platform_spec=spec)

    assert (target / "lib" / "libMaaCore.so").read_bytes() == b"ELF_CORE"
    assert (target / "lib" / "libonnxruntime.so.1.18").read_bytes() == b"ELF_ORT"
    assert (target / "lib" / "libonnxruntime.so").is_symlink()
    assert (target / "resource" / "tasks" / "tasks.json").is_file()
    assert not (target / "MAA.exe").exists()
    assert not (target / "README.txt").exists()
    assert res.extracted_resource_files == 1


def test_extract_tar_xz_supported(tmp_path: Path) -> None:
    archive = tmp_path / "sample.tar.xz"
    with tarfile.open(archive, "w:xz") as tf:
        data = b"hello xz"
        info = tarfile.TarInfo(name="pkg/resource/version.json")
        info.size = len(data)
        tf.addfile(info, io.BytesIO(data))

    dest = tmp_path / "xz_out"
    files = extract_archive(archive, dest, strip_components=1)
    assert len(files) == 1
    assert (dest / "resource" / "version.json").read_bytes() == b"hello xz"


@pytest.mark.parametrize(
    "evil_name",
    [
        "../escape.txt",
        "subdir/../../escape.txt",
        "/etc/passwd",
        "\\Windows\\System32\\evil.dll",
        "C:\\evil.dll",
    ],
)
def test_extract_zip_blocks_zip_slip(tmp_path: Path, evil_name: str) -> None:
    archive = tmp_path / "evil.zip"
    with zipfile.ZipFile(archive, "w") as zf:
        zf.writestr(evil_name, "pwned")

    with pytest.raises(ArchiveSecurityError) as exc_info:
        extract_archive(archive, tmp_path / "dest")
    assert exc_info.value.code == ErrorCode.VALIDATION_REJECTED


def test_extract_zip_blocks_symlink(tmp_path: Path) -> None:
    archive = tmp_path / "symlink.zip"
    with zipfile.ZipFile(archive, "w") as zf:
        zi = zipfile.ZipInfo("link_out")
        zi.create_system = 3  # Unix
        zi.external_attr = (stat.S_IFLNK | 0o777) << 16
        zf.writestr(zi, "/etc/passwd")

    with pytest.raises(ArchiveSecurityError) as exc_info:
        extract_archive(archive, tmp_path / "dest", allow_safe_symlinks=False)
    assert exc_info.value.code == ErrorCode.VALIDATION_REJECTED

    # Even with allow_safe_symlinks=True, absolute symlink target is rejected!
    with pytest.raises(ArchiveSecurityError):
        extract_archive(archive, tmp_path / "dest2", allow_safe_symlinks=True)


@pytest.mark.parametrize("link_target", ["/etc/passwd", "../../outside.txt"])
def test_extract_tar_blocks_escaping_symlink(tmp_path: Path, link_target: str) -> None:
    archive = tmp_path / "evil_sym.tar.gz"
    with tarfile.open(archive, "w:gz") as tf:
        sym = tarfile.TarInfo(name="lib/libevil.so")
        sym.type = tarfile.SYMTYPE
        sym.linkname = link_target
        tf.addfile(sym)

    with pytest.raises(ArchiveSecurityError) as exc_info:
        extract_archive(archive, tmp_path / "dest", allow_safe_symlinks=True)
    assert exc_info.value.code == ErrorCode.VALIDATION_REJECTED


def test_macos_quarantine_and_codesign_helpers(tmp_path: Path) -> None:
    lib_dir = tmp_path / "lib"
    lib_dir.mkdir()
    dylib_good = lib_dir / "libGood.dylib"
    dylib_bad = lib_dir / "libMaaCore.dylib"
    dylib_good.write_bytes(b"mach-o")
    dylib_bad.write_bytes(b"mach-o")

    calls: list[list[str]] = []

    def fake_runner(cmd: list[str]) -> subprocess.CompletedProcess[str]:
        calls.append(cmd)
        if cmd[0] == "xattr":
            return subprocess.CompletedProcess(
                cmd, 1, "", "xattr: No such xattr: com.apple.quarantine"
            )
        if cmd[:2] == ["codesign", "--verify"]:
            rc = 0 if cmd[-1].endswith("libGood.dylib") else 1
            return subprocess.CompletedProcess(cmd, rc, "", "")
        if cmd[:3] == ["codesign", "--force", "--sign"]:
            return subprocess.CompletedProcess(cmd, 0, "", "")
        return subprocess.CompletedProcess(cmd, 1, "", "unexpected")

    assert clear_macos_quarantine(tmp_path, runner=fake_runner) is True
    signed = codesign_macos_libs(lib_dir, force=False, runner=fake_runner)
    assert signed == [dylib_bad]
    assert ["codesign", "--force", "--sign", "-", str(dylib_bad)] in calls

    # Force mode signs all dylibs
    signed_all = codesign_macos_libs(lib_dir, force=True, runner=fake_runner)
    assert signed_all == [dylib_good, dylib_bad]


@respx.mock
async def test_download_and_extract_keep_event_loop_responsive(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """M4 regression: SHA-256 verification and archive extraction offload off the event loop."""
    import maacp.core.install.core_pkg as core_pkg_mod
    import maacp.core.install.download as download_mod
    from maacp.core.install.core_pkg import CoreUpdateCheck, install_core_package
    from maacp.paths import Paths

    # Build a small valid Core tar.gz archive
    archive_buf = io.BytesIO()
    with tarfile.open(fileobj=archive_buf, mode="w:gz") as tf:
        for name, data in [
            ("lib/libMaaCore.so", b"ELF_CORE"),
            ("resource/tasks/tasks.json", b'{"Fight":{}}'),
        ]:
            info = tarfile.TarInfo(name=name)
            info.size = len(data)
            tf.addfile(info, io.BytesIO(data))
    archive_bytes = archive_buf.getvalue()
    expected_sha = hashlib.sha256(archive_bytes).hexdigest()

    url = "https://files.example/MAA-v6.23.5-linux-x86_64.tar.gz"
    respx.get(url).mock(return_value=httpx.Response(200, content=archive_bytes))

    orig_sha = download_mod.compute_file_sha256
    orig_extract = core_pkg_mod.extract_core_archive

    def slow_sha(path: Path, *, chunk_size: int = 65_536) -> str:
        time.sleep(0.15)
        return orig_sha(path, chunk_size=chunk_size)

    def slow_extract(*args: object, **kwargs: object) -> object:
        time.sleep(0.15)
        return orig_extract(*args, **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(download_mod, "compute_file_sha256", slow_sha)
    monkeypatch.setattr(core_pkg_mod, "extract_core_archive", slow_extract)

    async def fake_check_core_update(*args: object, **kwargs: object) -> CoreUpdateCheck:
        return CoreUpdateCheck(
            current=None,
            latest="v6.23.5",
            update_available=True,
            source="github",
            channel="stable",
            asset_name="MAA-v6.23.5-linux-x86_64.tar.gz",
            download_url=url,
            sha256=expected_sha,
            size=len(archive_bytes),
        )

    monkeypatch.setattr(core_pkg_mod, "check_core_update", fake_check_core_update)

    paths = Paths.resolve(data_dir=tmp_path / "home", env={})
    paths.ensure_base_dirs()
    spec = resolve_platform_spec(os_name="Linux", arch="x86_64")

    ticks = 0
    done = False

    async def heartbeat() -> None:
        nonlocal ticks
        while not done:
            ticks += 1
            await asyncio.sleep(0.01)

    hb_task = asyncio.create_task(heartbeat())
    try:
        res = await install_core_package(
            paths,
            platform_spec=spec,
            selftest_cb=lambda _lib_dir: "v6.23.5",
        )
    finally:
        done = True
        await hb_task

    assert res.tag == "v6.23.5"
    assert res.sha256 == expected_sha
    assert ticks >= 5, f"Event loop was blocked during install/hash/extract (ticks={ticks})"
