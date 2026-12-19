# SPDX-License-Identifier: AGPL-3.0-only
"""Optional Google Android `platform-tools` (`adb`) downloader for `--with-adb`."""

from __future__ import annotations

import asyncio
import logging
import os
import shutil
import stat
import sys
from dataclasses import dataclass
from pathlib import Path

import httpx

from maacp.core.install.download import ProgressCallback, download_file
from maacp.core.install.extract import (
    CommandRunner,
    clear_macos_quarantine,
    extract_archive,
)
from maacp.core.install.platform import (
    PlatformAssetSpec,
    apply_download_proxy,
    resolve_platform_spec,
)
from maacp.errors import ErrorCode, MaacpError
from maacp.paths import Paths

logger = logging.getLogger("maacp.installer.adb_tools")

LINUX_ARM64_ADB_HINT = (
    "Google does not publish official Android platform-tools binaries for Linux arm64. "
    "Install adb using your system package manager, e.g.: `sudo apt install adb` "
    "(Debian/Ubuntu), `sudo dnf install android-tools` (Fedora), or "
    "`sudo pacman -S android-tools` (Arch)."
)


@dataclass(frozen=True, slots=True)
class AdbInstallResult:
    """Outcome of installing Google Android platform-tools into `tools/platform-tools/`."""

    installed: bool
    adb_path: Path | None
    platform_tools_dir: Path
    unsupported_platform: bool = False
    hint: str | None = None
    sha256: str | None = None


def _map_platform_tools_member(rel_posix: str) -> str | None:
    """Normalize `platform-tools/...` entries so they extract directly into target dir."""
    parts = rel_posix.split("/")
    if parts and parts[0] == "platform-tools":
        sub = "/".join(parts[1:])
        return sub or None
    return rel_posix


def get_installed_adb_tools_path(
    paths: Paths,
    *,
    platform_spec: PlatformAssetSpec | None = None,
) -> Path | None:
    """Return path to bundled `adb` binary if installed under `tools/platform-tools/`."""
    spec = platform_spec or resolve_platform_spec()
    candidate = paths.platform_tools_dir / spec.adb_exe_name
    return candidate if candidate.is_file() else None


def _reset_dir(path: Path) -> None:
    if path.exists():
        shutil.rmtree(path)
    path.mkdir(parents=True, exist_ok=True)


def _finalize_adb_dir(
    extracted_dir: Path,
    target_dir: Path,
    spec: PlatformAssetSpec,
    command_runner: CommandRunner | None,
) -> Path:
    adb_staged = extracted_dir / spec.adb_exe_name
    if not adb_staged.is_file():
        raise MaacpError(
            ErrorCode.UPSTREAM_ERROR,
            f"Downloaded platform-tools archive did not contain {spec.adb_exe_name}",
            details={"platform": spec.platform_key, "expected_binary": spec.adb_exe_name},
        )

    if os.name == "posix":
        current_mode = adb_staged.stat().st_mode
        os.chmod(
            adb_staged,
            current_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH,
        )

    if target_dir.exists():
        shutil.rmtree(target_dir)
    target_dir.parent.mkdir(parents=True, exist_ok=True)
    shutil.move(str(extracted_dir), str(target_dir))

    if sys.platform == "darwin" and spec.os_name == "macos":
        clear_macos_quarantine(target_dir, runner=command_runner)

    return target_dir / spec.adb_exe_name


async def install_adb_platform_tools(
    paths: Paths,
    *,
    platform_spec: PlatformAssetSpec | None = None,
    download_url: str | None = None,
    download_proxy: str = "",
    expected_sha256: str | None = None,
    http_client: httpx.AsyncClient | None = None,
    progress_cb: ProgressCallback | None = None,
    command_runner: CommandRunner | None = None,
) -> AdbInstallResult:
    """Download and extract Google `platform-tools` (`adb`) into `tools/platform-tools/`.

    On Linux arm64 (where Google does not ship official platform-tools), returns an
    `AdbInstallResult` with `installed=False`, `unsupported_platform=True`, and a clear
    system package manager installation hint (`apt install adb`).
    """
    spec = platform_spec or resolve_platform_spec()
    target_dir = paths.platform_tools_dir

    effective_url = download_url if download_url is not None else spec.adb_platform_tools_url
    if not effective_url:
        logger.warning(
            "Skipping platform-tools download on %s: %s",
            spec.platform_key,
            LINUX_ARM64_ADB_HINT,
        )
        return AdbInstallResult(
            installed=False,
            adb_path=None,
            platform_tools_dir=target_dir,
            unsupported_platform=True,
            hint=LINUX_ARM64_ADB_HINT,
        )

    final_url = apply_download_proxy(effective_url, download_proxy)
    staging_root = paths.tools_dir / ".staging" / "platform-tools"
    await asyncio.to_thread(staging_root.mkdir, parents=True, exist_ok=True)
    archive_path = staging_root / "platform-tools.zip"
    extracted_dir = staging_root / "extracted"

    dl_result = await download_file(
        final_url,
        archive_path,
        expected_sha256=expected_sha256,
        resume=True,
        progress_cb=progress_cb,
        client=http_client,
    )

    await asyncio.to_thread(_reset_dir, extracted_dir)

    try:
        await asyncio.to_thread(
            extract_archive,
            dl_result.path,
            extracted_dir,
            strip_components=0,
            map_path_fn=_map_platform_tools_member,
            allow_safe_symlinks=False,
        )

        final_adb = await asyncio.to_thread(
            _finalize_adb_dir, extracted_dir, target_dir, spec, command_runner
        )
        logger.info("Installed Android platform-tools to %s", final_adb)
        return AdbInstallResult(
            installed=True,
            adb_path=final_adb,
            platform_tools_dir=target_dir,
            unsupported_platform=False,
            sha256=dl_result.sha256,
        )
    finally:
        await asyncio.to_thread(shutil.rmtree, staging_root, ignore_errors=True)


__all__ = [
    "LINUX_ARM64_ADB_HINT",
    "AdbInstallResult",
    "get_installed_adb_tools_path",
    "install_adb_platform_tools",
]
