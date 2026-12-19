# SPDX-License-Identifier: AGPL-3.0-only
"""MaaResource commit-based hot-update installer (ARCHITECTURE.md §7.2)."""

from __future__ import annotations

import asyncio
import json
import logging
import shutil
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import httpx

from maacp.core.install.core_pkg import PhaseCallback
from maacp.core.install.download import ProgressCallback, download_file
from maacp.core.install.extract import extract_archive
from maacp.core.install.github import MAA_RESOURCE_REPO, GitHubClient
from maacp.core.install.mirrorchyan import (
    MIRRORCHYAN_MAA_RESOURCE_ID,
    MirrorchyanClient,
)
from maacp.errors import ErrorCode, MaacpError
from maacp.paths import Paths
from maacp.util.atomic import atomic_write_json
from maacp.util.platform import utc_now_iso

logger = logging.getLogger("maacp.installer.resource")


@dataclass(frozen=True, slots=True)
class ResourceCheckResult:
    """Result of checking MaaResource upstream version against installed overlay."""

    current_sha: str | None
    latest_sha: str | None
    last_updated: str | None
    update_available: bool
    source: str
    download_url: str | None = None
    sha256: str | None = None
    size: int | None = None


@dataclass(frozen=True, slots=True)
class ResourceInstallResult:
    """Result of installing a MaaResource overlay snapshot."""

    sha: str
    overlay_dir: Path
    last_updated: str | None
    activity: Any
    gacha: Any
    source: str
    installed_at: str


def read_current_resource_manifest(paths: Paths) -> dict[str, Any] | None:
    """Read `resource-overlay/current.json` if present and valid JSON."""
    if not paths.resource_overlay_current_json.is_file():
        return None
    try:
        data = json.loads(paths.resource_overlay_current_json.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else None
    except (OSError, ValueError):
        return None


def _read_resource_version_json(overlay_dir: Path) -> dict[str, Any]:
    version_file = overlay_dir / "resource" / "version.json"
    if not version_file.is_file():
        return {}
    try:
        data = json.loads(version_file.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def _map_resource_member(rel_posix: str) -> str | None:
    """Selectively extract `resource/**` and `cache/**` from a MaaResource archive."""
    parts = rel_posix.split("/")
    for idx, segment in enumerate(parts[:-1]):
        if segment in ("resource", "cache"):
            sub = "/".join(parts[idx:])
            return sub
    return None


def _reset_dir(path: Path) -> None:
    if path.exists():
        shutil.rmtree(path)
    path.mkdir(parents=True, exist_ok=True)


def _promote_dir(src: Path, dst: Path) -> None:
    dst.parent.mkdir(parents=True, exist_ok=True)
    if dst.exists():
        shutil.rmtree(dst)
    shutil.move(str(src), str(dst))


def _prune_old_resource_overlays(
    paths: Paths,
    *,
    keep_shas: set[str],
    retain_count: int = 2,
) -> list[str]:
    """Remove old `resource-overlay/<sha>` directories, retaining recent versions."""
    root = paths.resource_overlay_dir
    if not root.is_dir():
        return []

    candidates: list[Path] = []
    for entry in root.iterdir():
        if not entry.is_dir() or entry.name.startswith("."):
            continue
        candidates.append(entry)

    # Sort newest modification time first
    candidates.sort(key=lambda p: p.stat().st_mtime, reverse=True)
    preserved = set(keep_shas)
    for entry in candidates:
        if len(preserved) >= retain_count:
            break
        preserved.add(entry.name)

    removed: list[str] = []
    for entry in candidates:
        if entry.name not in preserved:
            shutil.rmtree(entry, ignore_errors=True)
            removed.append(entry.name)
    return removed


async def check_resource_update(
    paths: Paths,
    *,
    source: str = "github",
    channel: str = "stable",
    branch: str = "main",
    github_client: GitHubClient | None = None,
    mirrorchyan_client: MirrorchyanClient | None = None,
) -> ResourceCheckResult:
    """Check whether a newer MaaResource snapshot is available."""
    manifest = read_current_resource_manifest(paths)
    current_sha = str(manifest["sha"]) if manifest and manifest.get("sha") else None
    last_updated = (
        str(manifest["last_updated"]) if manifest and manifest.get("last_updated") else None
    )

    if source == "mirrorchyan":
        mc = mirrorchyan_client or MirrorchyanClient()
        rel = await mc.get_latest(
            MIRRORCHYAN_MAA_RESOURCE_ID,
            current_version=current_sha or "",
            channel=channel,
            include_platform=False,
        )
        return ResourceCheckResult(
            current_sha=current_sha,
            latest_sha=rel.version_name,
            last_updated=last_updated,
            update_available=(current_sha != rel.version_name),
            source="mirrorchyan",
            download_url=rel.url,
            sha256=rel.sha256,
            size=rel.filesize,
        )

    if source != "github":
        raise MaacpError(
            ErrorCode.SCHEMA_INVALID,
            f"Unsupported MaaResource source: {source}",
            details={"source": source},
        )

    gh = github_client or GitHubClient()
    commit = await gh.get_latest_commit(MAA_RESOURCE_REPO, branch=branch)
    return ResourceCheckResult(
        current_sha=current_sha,
        latest_sha=commit.sha,
        last_updated=last_updated,
        update_available=(current_sha != commit.sha),
        source="github",
        download_url=commit.tarball_url,
    )


async def install_resource_overlay(
    paths: Paths,
    *,
    source: str = "github",
    channel: str = "stable",
    branch: str = "main",
    github_client: GitHubClient | None = None,
    mirrorchyan_client: MirrorchyanClient | None = None,
    http_client: httpx.AsyncClient | None = None,
    progress_cb: ProgressCallback | None = None,
    phase_cb: PhaseCallback | None = None,
    retain_versions: int = 2,
) -> ResourceInstallResult:
    """Download, extract, and atomically activate the latest MaaResource overlay."""
    check = await check_resource_update(
        paths,
        source=source,
        channel=channel,
        branch=branch,
        github_client=github_client,
        mirrorchyan_client=mirrorchyan_client,
    )

    if not check.latest_sha or not check.download_url:
        hint = (
            "Configure mirrorchyan.cdk (MAACP_MIRRORCHYAN__CDK) or use --source github."
            if source == "mirrorchyan"
            else None
        )
        raise MaacpError(
            ErrorCode.UPSTREAM_ERROR,
            f"Unable to obtain MaaResource download URL from {source}",
            details={"source": source, "latest_sha": check.latest_sha},
            hint=hint,
        )

    sha = check.latest_sha
    staging_root = paths.resource_overlay_dir / ".staging" / sha
    await asyncio.to_thread(staging_root.mkdir, parents=True, exist_ok=True)
    archive_ext = ".zip" if check.download_url.lower().endswith(".zip") else ".tar.gz"
    archive_path = staging_root / f"MaaResource-{sha}{archive_ext}"
    extracted_dir = staging_root / "extracted"

    if phase_cb:
        phase_cb("download")

    dl_result = await download_file(
        check.download_url,
        archive_path,
        expected_sha256=check.sha256,
        expected_size=check.size if check.sha256 is None else None,
        resume=True,
        progress_cb=progress_cb,
        client=http_client,
    )

    if phase_cb:
        phase_cb("extract")

    await asyncio.to_thread(_reset_dir, extracted_dir)

    try:
        extracted = await asyncio.to_thread(
            extract_archive,
            dl_result.path,
            extracted_dir,
            strip_components=0,
            map_path_fn=_map_resource_member,
            allow_safe_symlinks=False,
        )
        if not extracted or not (extracted_dir / "resource").is_dir():
            raise MaacpError(
                ErrorCode.UPSTREAM_ERROR,
                f"MaaResource archive for {sha} did not contain a resource/ directory",
                details={"sha": sha, "source": source},
            )

        version_meta = await asyncio.to_thread(_read_resource_version_json, extracted_dir)
        last_updated = (
            str(version_meta["last_updated"]) if version_meta.get("last_updated") else None
        )
        activity = version_meta.get("activity")
        gacha = version_meta.get("gacha")

        final_dir = paths.resource_overlay_sha_dir(sha)
        await asyncio.to_thread(_promote_dir, extracted_dir, final_dir)

        if phase_cb:
            phase_cb("switch")

        installed_at = utc_now_iso()
        manifest: dict[str, Any] = {
            "sha": sha,
            "last_updated": last_updated,
            "installed_at": installed_at,
            "source": source,
            "activity": activity,
            "gacha": gacha,
        }
        await asyncio.to_thread(atomic_write_json, paths.resource_overlay_current_json, manifest)

        keep = {sha}
        if check.current_sha:
            keep.add(check.current_sha)
        await asyncio.to_thread(
            _prune_old_resource_overlays, paths, keep_shas=keep, retain_count=retain_versions
        )

        logger.info("Activated MaaResource overlay %s (last_updated=%s)", sha[:12], last_updated)
        return ResourceInstallResult(
            sha=sha,
            overlay_dir=final_dir,
            last_updated=last_updated,
            activity=activity,
            gacha=gacha,
            source=source,
            installed_at=installed_at,
        )
    finally:
        await asyncio.to_thread(shutil.rmtree, staging_root, ignore_errors=True)


__all__ = [
    "ResourceCheckResult",
    "ResourceInstallResult",
    "check_resource_update",
    "install_resource_overlay",
    "read_current_resource_manifest",
]
