# SPDX-License-Identifier: AGPL-3.0-only
"""Central InstallManager coordinating Core, MaaResource, Activity data, and ADB tools.

Satisfies `maacp.daemon.services.InstallerProtocol` and implements ARCHITECTURE.md §7
and MCP_SPEC.md §8.6 (`maa_update`).
"""

from __future__ import annotations

import asyncio
import contextlib
import inspect
import logging
import shutil
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal, cast

import httpx
from filelock import FileLock, Timeout

from maacp.config import Settings
from maacp.core.install.activity import (
    DEFAULT_ACTIVITY_TASKS_URL,
    DEFAULT_STAGE_ACTIVITY_URL,
    get_activity_status,
    update_activity_data,
)
from maacp.core.install.adb_tools import (
    get_installed_adb_tools_path,
    install_adb_platform_tools,
)
from maacp.core.install.core_pkg import (
    SelfTestCallback,
    check_core_update,
    install_core_package,
    read_current_core_manifest,
    read_previous_core_manifest,
)
from maacp.core.install.download import ProgressCallback
from maacp.core.install.extract import CommandRunner
from maacp.core.install.github import (
    DEFAULT_GITHUB_CODELOAD_BASE,
    DEFAULT_GITHUB_RAW_BASE,
    GitHubClient,
    ReleaseChannel,
)
from maacp.core.install.mirrorchyan import (
    DEFAULT_MIRRORCHYAN_API_BASE,
    MirrorchyanClient,
)
from maacp.core.install.platform import PlatformAssetSpec, resolve_platform_spec
from maacp.core.install.resource import (
    check_resource_update,
    install_resource_overlay,
    read_current_resource_manifest,
)

if TYPE_CHECKING:
    from maacp.daemon.services import InstanceManagerProtocol
from maacp.errors import ErrorCode, MaacpError
from maacp.instance.state import InstanceState
from maacp.paths import Paths
from maacp.util.atomic import atomic_write_json
from maacp.util.platform import utc_now_iso
from maacp.util.ulid import new_prefixed_id

logger = logging.getLogger("maacp.installer.manager")

UpdateComponent = Literal["core", "resource", "activity", "all"]
UpdatePhase = Literal["download", "verify", "extract", "selftest", "switch"]

VALID_COMPONENTS: frozenset[str] = frozenset({"core", "resource", "activity", "all"})
VALID_CHANNELS: frozenset[str] = frozenset({"stable", "beta", "alpha"})
VALID_SOURCES: frozenset[str] = frozenset({"github", "mirrorchyan"})

RunningInstancesCallback = Callable[[], Sequence[str]]
CoreSwitchedCallback = Callable[[bool], Awaitable[None] | None]


@dataclass(slots=True)
class UpdateProgress:
    """Mutable progress tracker exposed via `in_progress` during active updates."""

    op_id: str
    component: str
    phase: str = "download"
    bytes_done: int = 0
    bytes_total: int | None = None
    started_at: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "op_id": self.op_id,
            "component": self.component,
            "phase": self.phase,
            "bytes_done": self.bytes_done,
            "bytes_total": self.bytes_total,
        }


class InstallManager:
    """Built-in cross-platform installer & hot-updater for MAA Core, MaaResource, and activity data.

    Conforms to `maacp.daemon.services.InstallerProtocol`.
    """

    def __init__(
        self,
        settings: Settings,
        paths: Paths | None = None,
        *,
        platform_spec: PlatformAssetSpec | None = None,
        running_instances_cb: RunningInstancesCallback | None = None,
        on_core_switched_cb: CoreSwitchedCallback | None = None,
        selftest_cb: SelfTestCallback | None = None,
        command_runner: CommandRunner | None = None,
        github_client: GitHubClient | None = None,
        mirrorchyan_client: MirrorchyanClient | None = None,
        http_client: httpx.AsyncClient | None = None,
        github_codeload_base: str = DEFAULT_GITHUB_CODELOAD_BASE,
        github_raw_base: str = DEFAULT_GITHUB_RAW_BASE,
        mirrorchyan_api_base: str = DEFAULT_MIRRORCHYAN_API_BASE,
        stage_activity_url: str = DEFAULT_STAGE_ACTIVITY_URL,
        activity_tasks_url: str = DEFAULT_ACTIVITY_TASKS_URL,
        adb_download_url: str | None = None,
        retain_versions: int = 2,
    ) -> None:
        self._settings = settings
        self._paths = paths or settings.paths
        self._platform_spec = platform_spec or resolve_platform_spec()
        self._running_instances_cb = running_instances_cb
        self._on_core_switched_cb = on_core_switched_cb
        self._selftest_cb = selftest_cb
        self._command_runner = command_runner

        self._external_github = github_client
        self._external_mirrorchyan = mirrorchyan_client
        self._external_http = http_client

        self._github_codeload_base = github_codeload_base
        self._github_raw_base = github_raw_base
        self._mirrorchyan_api_base = mirrorchyan_api_base
        self._stage_activity_url = stage_activity_url
        self._activity_tasks_url = activity_tasks_url
        self._adb_download_url = adb_download_url
        self._retain_versions = max(2, retain_versions)

        self._lock = asyncio.Lock()
        self._in_progress: UpdateProgress | None = None
        self._bg_task: asyncio.Task[dict[str, Any]] | None = None
        self._last_result: dict[str, Any] | None = None
        self._last_error: dict[str, Any] | None = None

    @property
    def paths(self) -> Paths:
        return self._paths

    @property
    def platform_spec(self) -> PlatformAssetSpec:
        return self._platform_spec

    @property
    def in_progress(self) -> dict[str, Any] | None:
        """Return serialized in-progress update status, or `None` when idle."""
        return self._in_progress.to_dict() if self._in_progress is not None else None

    @property
    def last_result(self) -> dict[str, Any] | None:
        """Return the result dict of the most recently completed background update."""
        return self._last_result

    @property
    def last_error(self) -> dict[str, Any] | None:
        """Return the serialized error dict of the most recently failed background update."""
        return self._last_error

    def bind_instance_manager(self, instance_manager: InstanceManagerProtocol) -> None:
        """Attach an `InstanceManager` for running-instance blocking and stale notification."""

        def _get_running() -> list[str]:
            return [
                info.instance_id
                for info in instance_manager.list_instances()
                if info.state == InstanceState.RUNNING
            ]

        async def _on_switched(restart_workers: bool) -> None:
            instance_manager.mark_all_stale()
            if not restart_workers:
                return
            for info in instance_manager.list_instances():
                if info.state != InstanceState.IDLE or not info.address:
                    continue
                try:
                    await instance_manager.disconnect(info.instance_id, force=False, forget=False)
                    await instance_manager.connect(
                        address=info.address,
                        instance_id=info.instance_id,
                        adb_path=info.adb_path,
                        config=info.config,
                        touch_mode=info.touch_mode,
                        client_type=info.client_type,
                        auto_reconnect=info.auto_reconnect,
                    )
                except Exception as exc:
                    logger.warning(
                        "Failed to restart worker for instance %s after update: %s",
                        info.instance_id,
                        exc,
                    )

        self._running_instances_cb = _get_running
        self._on_core_switched_cb = _on_switched

    def _build_github_client(self) -> tuple[GitHubClient, bool]:
        if self._external_github is not None:
            return self._external_github, False
        return (
            GitHubClient(
                api_base=self._settings.core.github_api,
                codeload_base=self._github_codeload_base,
                raw_base=self._github_raw_base,
                download_proxy=self._settings.core.download_proxy,
                client=self._external_http,
            ),
            True,
        )

    def _build_mirrorchyan_client(self) -> tuple[MirrorchyanClient, bool]:
        if self._external_mirrorchyan is not None:
            return self._external_mirrorchyan, False
        return (
            MirrorchyanClient(
                cdk=self._settings.mirrorchyan.cdk,
                api_base=self._mirrorchyan_api_base,
                client=self._external_http,
            ),
            True,
        )

    def _validate_component(self, component: str) -> UpdateComponent:
        if component not in VALID_COMPONENTS:
            raise MaacpError(
                ErrorCode.SCHEMA_INVALID,
                f"Invalid update component: {component!r}",
                details={"component": component, "allowed": sorted(VALID_COMPONENTS)},
            )
        return cast(UpdateComponent, component)

    def _resolve_channel(self, channel: str | None) -> ReleaseChannel:
        effective = channel if channel is not None else self._settings.core.channel
        if effective not in VALID_CHANNELS:
            raise MaacpError(
                ErrorCode.SCHEMA_INVALID,
                f"Invalid release channel: {effective!r}",
                details={"channel": effective, "allowed": sorted(VALID_CHANNELS)},
            )
        return cast(ReleaseChannel, effective)

    def _resolve_source(self, source: str | None) -> str:
        effective = source if source is not None else self._settings.core.source
        if effective not in VALID_SOURCES:
            raise MaacpError(
                ErrorCode.SCHEMA_INVALID,
                f"Invalid download source: {effective!r}",
                details={"source": effective, "allowed": sorted(VALID_SOURCES)},
            )
        return effective

    def _ensure_no_running_instances(self) -> None:
        if self._running_instances_cb is None:
            return
        running = [str(inst_id) for inst_id in self._running_instances_cb()]
        if running:
            raise MaacpError(
                ErrorCode.UPDATE_BLOCKED,
                f"Update blocked while instances are running: {', '.join(running)}",
                details={"running": running},
                hint="Stop active runs via `run_stop` or wait for completion before updating.",
            )

    def _acquire_file_lock(self) -> FileLock:
        self._paths.core_dir.mkdir(parents=True, exist_ok=True)
        return FileLock(str(self._paths.core_dir / ".install.lock"))

    async def _notify_core_switched(self, restart_workers: bool) -> None:
        if self._on_core_switched_cb is None:
            return
        res = self._on_core_switched_cb(restart_workers)
        if inspect.isawaitable(res):
            await res

    def resolve_core_dir(self) -> Path | None:
        """Resolve active Core version root directory (explicit override > current.json)."""
        if self._paths.explicit_core_dir is not None:
            return self._paths.explicit_core_dir if self._paths.explicit_core_dir.is_dir() else None
        manifest = read_current_core_manifest(self._paths)
        if not manifest:
            return None
        rel = manifest.get("path")
        if isinstance(rel, str) and rel.strip():
            candidate = self._paths.core_dir / rel
            if candidate.is_dir():
                return candidate
        tag = manifest.get("tag")
        if isinstance(tag, str) and tag.strip():
            candidate = self._paths.core_version_dir(tag)
            if candidate.is_dir():
                return candidate
        return None

    def resolve_core_lib_dir(self) -> Path | None:
        """Resolve active Core shared library directory."""
        core_root = self.resolve_core_dir()
        if core_root is None:
            return None
        lib_sub = core_root / "lib"
        if lib_sub.is_dir():
            return lib_sub
        # User-supplied explicit MAA directory may place lib directly in root.
        if (core_root / self._platform_spec.maacore_lib_name).is_file():
            return core_root
        return None

    def resolve_resource_dirs(self, *, client_type: str = "Official") -> list[Path]:
        """Build ordered `AsstLoadResource` overlay directories per ARCHITECTURE.md §7.4."""
        dirs: list[Path] = []
        core_root = self.resolve_core_dir()
        if core_root is not None and (core_root / "resource").is_dir():
            dirs.append(core_root)

        res_manifest = read_current_resource_manifest(self._paths)
        if res_manifest and isinstance(res_manifest.get("sha"), str):
            overlay_root = self._paths.resource_overlay_sha_dir(res_manifest["sha"])
            if overlay_root.is_dir():
                dirs.append(overlay_root)
                cache_dir = overlay_root / "cache"
                if cache_dir.is_dir():
                    dirs.append(cache_dir)

        if self._paths.activity_tasks_json.is_file():
            dirs.append(self._paths.activity_overlay_dir)

        if client_type not in ("Official", "Bilibili") and dirs:
            for base in reversed(dirs):
                global_dir = base / "resource" / "global" / client_type
                if global_dir.is_dir():
                    dirs.append(global_dir)
                    break

        return dirs

    def current_status(self) -> dict[str, Any]:
        """Return installed Core/Resource/Activity/ADB status (satisfies `InstallerProtocol`)."""
        core_manifest = read_current_core_manifest(self._paths)
        prev_manifest = read_previous_core_manifest(self._paths)
        res_manifest = read_current_resource_manifest(self._paths)
        activity_status = get_activity_status(self._paths)

        core_root = self.resolve_core_dir()
        lib_dir = self.resolve_core_lib_dir()
        installed = lib_dir is not None and (
            (lib_dir / self._platform_spec.maacore_lib_name).is_file()
            or any(lib_dir.iterdir())
        )
        version = (
            str(core_manifest["tag"])
            if core_manifest and core_manifest.get("tag")
            else ("explicit" if self._paths.explicit_core_dir and installed else None)
        )
        previous_version = (
            str(prev_manifest["tag"])
            if prev_manifest and prev_manifest.get("tag")
            else None
        )
        adb_path = get_installed_adb_tools_path(self._paths, platform_spec=self._platform_spec)

        return {
            "installed": installed,
            "version": version,
            "path": str(core_root) if core_root else None,
            "lib_dir": str(lib_dir) if lib_dir else None,
            "resource_dir": (
                str(core_root / "resource")
                if core_root and (core_root / "resource").is_dir()
                else None
            ),
            "source": str(core_manifest["source"])
            if core_manifest and core_manifest.get("source")
            else None,
            "previous_version": previous_version,
            "resource_sha": (
                str(res_manifest["sha"])
                if res_manifest and res_manifest.get("sha")
                else None
            ),
            "resource_last_updated": (
                str(res_manifest["last_updated"])
                if res_manifest and res_manifest.get("last_updated")
                else None
            ),
            "activity_updated_at": activity_status["updated_at"],
            "activity_stale": activity_status["stale"],
            "adb_tools_installed": adb_path is not None,
            "adb_tools_path": str(adb_path) if adb_path else None,
            "update_in_progress": self.in_progress,
            "resource_dirs": [str(p) for p in self.resolve_resource_dirs()],
        }

    def status(self) -> dict[str, Any]:
        """Alias for `current_status()`."""
        return self.current_status()

    def _switch_core_manifest(
        self,
        *,
        tag: str,
        source: str,
        channel: str,
        sha256: str,
        core_version: str | None,
    ) -> dict[str, Any]:
        old_manifest = read_current_core_manifest(self._paths)
        new_manifest: dict[str, Any] = {
            "tag": tag,
            "path": f"versions/{tag}",
            "installed_at": utc_now_iso(),
            "source": source,
            "channel": channel,
            "sha256": sha256,
            "core_version": core_version or tag,
        }

        if old_manifest is not None and old_manifest.get("tag") != tag:
            atomic_write_json(self._paths.core_previous_json, old_manifest)

        atomic_write_json(self._paths.core_current_json, new_manifest)
        self._prune_core_versions(
            keep_tags={
                tag,
                *(
                    [str(old_manifest["tag"])]
                    if old_manifest and old_manifest.get("tag")
                    else []
                ),
            }
        )
        return new_manifest

    def _prune_core_versions(self, *, keep_tags: set[str]) -> list[str]:
        """Retain at most `self._retain_versions` recent Core versions under `core/versions/`."""
        versions_dir = self._paths.core_versions_dir
        if not versions_dir.is_dir():
            return []

        entries = [p for p in versions_dir.iterdir() if p.is_dir() and not p.name.startswith(".")]
        entries.sort(key=lambda p: p.stat().st_mtime, reverse=True)

        preserved = set(keep_tags)
        for entry in entries:
            if len(preserved) >= self._retain_versions:
                break
            preserved.add(entry.name)

        removed: list[str] = []
        for entry in entries:
            if entry.name not in preserved:
                shutil.rmtree(entry, ignore_errors=True)
                removed.append(entry.name)
                logger.info("Pruned old Core version %s", entry.name)
        return removed

    async def check_updates(
        self,
        *,
        component: str = "all",
        channel: str | None = None,
        source: str | None = None,
    ) -> dict[str, Any]:
        """Synchronously check upstream versions for Core, MaaResource, and Activity data.

        Matches `MCP_SPEC.md` §8.6 (`check_only=true`) and `InstallerProtocol.check_updates`.
        """
        comp = self._validate_component(component)
        eff_channel = self._resolve_channel(channel)
        eff_source = self._resolve_source(source)

        gh_client, owns_gh = self._build_github_client()
        mc_client, owns_mc = self._build_mirrorchyan_client()

        core_manifest = read_current_core_manifest(self._paths)
        res_manifest = read_current_resource_manifest(self._paths)
        activity_info = get_activity_status(self._paths)

        core_section: dict[str, Any] = {
            "current": (
                str(core_manifest["tag"])
                if core_manifest and core_manifest.get("tag")
                else None
            ),
            "latest": None,
            "update_available": False,
        }
        resource_section: dict[str, Any] = {
            "current_sha": (
                str(res_manifest["sha"]) if res_manifest and res_manifest.get("sha") else None
            ),
            "latest_sha": None,
            "last_updated": (
                str(res_manifest["last_updated"])
                if res_manifest and res_manifest.get("last_updated")
                else None
            ),
            "update_available": False,
        }

        try:
            if comp in ("core", "all"):
                core_check = await check_core_update(
                    self._paths,
                    channel=eff_channel,
                    source=eff_source,
                    platform_spec=self._platform_spec,
                    github_client=gh_client,
                    mirrorchyan_client=mc_client,
                )
                core_section = {
                    "current": core_check.current,
                    "latest": core_check.latest,
                    "update_available": core_check.update_available,
                    "source": core_check.source,
                    "channel": core_check.channel,
                }

            if comp in ("resource", "all"):
                res_check = await check_resource_update(
                    self._paths,
                    source=eff_source,
                    channel=eff_channel,
                    github_client=gh_client,
                    mirrorchyan_client=mc_client,
                )
                resource_section = {
                    "current_sha": res_check.current_sha,
                    "latest_sha": res_check.latest_sha,
                    "last_updated": res_check.last_updated,
                    "update_available": res_check.update_available,
                    "source": res_check.source,
                }
        finally:
            if owns_gh:
                await gh_client.aclose()
            if owns_mc:
                await mc_client.aclose()

        return {
            "ok": True,
            "core": core_section,
            "resource": resource_section,
            "activity": {
                "updated_at": activity_info["updated_at"],
                "stale": activity_info["stale"],
            },
            "in_progress": self.in_progress,
        }

    async def _execute_update_steps(
        self,
        *,
        component: UpdateComponent,
        channel: ReleaseChannel,
        source: str,
        restart_workers: bool,
        progress: UpdateProgress,
        progress_cb: ProgressCallback | None = None,
    ) -> dict[str, Any]:
        gh_client, owns_gh = self._build_github_client()
        mc_client, owns_mc = self._build_mirrorchyan_client()
        file_lock = self._acquire_file_lock()

        def _on_phase(phase: str) -> None:
            progress.phase = phase

        async def _on_progress(bytes_done: int, bytes_total: int | None) -> None:
            progress.bytes_done = bytes_done
            progress.bytes_total = bytes_total
            if progress_cb is not None:
                res = progress_cb(bytes_done, bytes_total)
                if inspect.isawaitable(res):
                    await res

        result: dict[str, Any] = {
            "ok": True,
            "op_id": progress.op_id,
            "component": component,
            "updated": {},
        }
        core_or_res_switched = False

        try:
            try:
                file_lock.acquire(timeout=0.1)
            except Timeout as exc:
                raise MaacpError(
                    ErrorCode.DATA_DIR_LOCKED,
                    "Another installation/update operation is holding the installer lock",
                    details={"lock_file": str(self._paths.core_dir / ".install.lock")},
                ) from exc

            try:
                if component in ("core", "all"):
                    self._ensure_no_running_instances()
                    core_res = await install_core_package(
                        self._paths,
                        channel=channel,
                        source=source,
                        platform_spec=self._platform_spec,
                        github_client=gh_client,
                        mirrorchyan_client=mc_client,
                        http_client=self._external_http,
                        selftest_cb=self._selftest_cb,
                        progress_cb=_on_progress,
                        phase_cb=_on_phase,
                        command_runner=self._command_runner,
                    )
                    # Re-check right before atomic manifest switch in case an instance started.
                    self._ensure_no_running_instances()
                    progress.phase = "switch"
                    manifest = await asyncio.to_thread(
                        self._switch_core_manifest,
                        tag=core_res.tag,
                        source=core_res.source,
                        channel=core_res.channel,
                        sha256=core_res.sha256,
                        core_version=core_res.core_version,
                    )
                    core_or_res_switched = True
                    result["updated"]["core"] = {
                        "tag": core_res.tag,
                        "path": str(core_res.version_dir),
                        "sha256": core_res.sha256,
                        "core_version": core_res.core_version,
                        "schemas_source": core_res.schemas_source,
                        "manifest": manifest,
                    }

                if component in ("resource", "all"):
                    self._ensure_no_running_instances()
                    res_install = await install_resource_overlay(
                        self._paths,
                        source=source,
                        channel=channel,
                        github_client=gh_client,
                        mirrorchyan_client=mc_client,
                        http_client=self._external_http,
                        progress_cb=_on_progress,
                        phase_cb=_on_phase,
                        retain_versions=self._retain_versions,
                    )
                    core_or_res_switched = True
                    result["updated"]["resource"] = {
                        "sha": res_install.sha,
                        "path": str(res_install.overlay_dir),
                        "last_updated": res_install.last_updated,
                        "source": res_install.source,
                    }

                if component in ("activity", "all"):
                    progress.phase = "download"
                    act_res = await update_activity_data(
                        self._paths,
                        stage_activity_url=self._stage_activity_url,
                        activity_tasks_url=self._activity_tasks_url,
                        http_client=self._external_http,
                    )
                    result["updated"]["activity"] = {
                        "updated_at": act_res.updated_at,
                        "stage_activity_updated": act_res.stage_activity.updated,
                        "tasks_updated": act_res.tasks.updated,
                    }
            finally:
                with contextlib.suppress(OSError):
                    file_lock.release()

            if core_or_res_switched:
                await self._notify_core_switched(restart_workers)

            return result
        finally:
            if owns_gh:
                await gh_client.aclose()
            if owns_mc:
                await mc_client.aclose()

    async def start_update(
        self,
        *,
        component: str = "all",
        channel: str | None = None,
        source: str | None = None,
        restart_workers: bool = False,
    ) -> dict[str, Any]:
        """Start an asynchronous background update (satisfies `InstallerProtocol.start_update`).

        Per MCP_SPEC.md §8.6:
        - If any instance is Running -> raises `UPDATE_BLOCKED`.
        - If an update is already running -> returns existing `in_progress`.
        - Otherwise launches background task and returns `{ok: true, started: true, op_id}`.
        """
        comp = self._validate_component(component)
        eff_channel = self._resolve_channel(channel)
        eff_source = self._resolve_source(source)

        self._ensure_no_running_instances()

        if self._in_progress is not None:
            return {
                "ok": True,
                "started": False,
                "already_in_progress": True,
                "op_id": self._in_progress.op_id,
                "in_progress": self._in_progress.to_dict(),
            }

        op_id = new_prefixed_id("upd")
        progress = UpdateProgress(
            op_id=op_id,
            component=comp,
            phase="download",
            bytes_done=0,
            bytes_total=None,
            started_at=utc_now_iso(),
        )
        self._in_progress = progress
        self._last_error = None

        async def _runner() -> dict[str, Any]:
            async with self._lock:
                try:
                    res = await self._execute_update_steps(
                        component=comp,
                        channel=eff_channel,
                        source=eff_source,
                        restart_workers=restart_workers,
                        progress=progress,
                    )
                    self._last_result = res
                    return res
                except MaacpError as exc:
                    self._last_error = exc.to_dict()
                    logger.error("Background update %s failed: %s", op_id, exc)
                    raise
                except Exception as exc:
                    self._last_error = {
                        "code": ErrorCode.INTERNAL.value,
                        "message": str(exc),
                    }
                    logger.exception("Unexpected error in background update %s", op_id)
                    raise
                finally:
                    self._in_progress = None

        self._bg_task = asyncio.create_task(_runner(), name=f"maacp-update-{op_id}")
        return {
            "ok": True,
            "started": True,
            "op_id": op_id,
            "in_progress": progress.to_dict(),
        }

    async def wait_for_current_update(self) -> dict[str, Any] | None:
        """Await the currently running background update task, if any."""
        if self._bg_task is None:
            return self._last_result
        return await self._bg_task

    async def update(
        self,
        *,
        component: str = "all",
        check_only: bool = True,
        channel: str | None = None,
        source: str | None = None,
        restart_workers: bool = False,
        wait: bool = False,
        progress_cb: ProgressCallback | None = None,
    ) -> dict[str, Any]:
        """Unified update entry point for MCP `maa_update` and CLI `maacp update`."""
        if check_only:
            return await self.check_updates(
                component=component,
                channel=channel,
                source=source,
            )

        if not wait:
            return await self.start_update(
                component=component,
                channel=channel,
                source=source,
                restart_workers=restart_workers,
            )

        comp = self._validate_component(component)
        eff_channel = self._resolve_channel(channel)
        eff_source = self._resolve_source(source)
        self._ensure_no_running_instances()

        async with self._lock:
            op_id = new_prefixed_id("upd")
            progress = UpdateProgress(
                op_id=op_id,
                component=comp,
                phase="download",
                started_at=utc_now_iso(),
            )
            self._in_progress = progress
            self._last_error = None
            try:
                res = await self._execute_update_steps(
                    component=comp,
                    channel=eff_channel,
                    source=eff_source,
                    restart_workers=restart_workers,
                    progress=progress,
                    progress_cb=progress_cb,
                )
                self._last_result = res
                return res
            except MaacpError as exc:
                self._last_error = exc.to_dict()
                raise
            finally:
                self._in_progress = None

    async def install(
        self,
        *,
        channel: str | None = None,
        source: str | None = None,
        with_adb: bool = False,
        core_only: bool = False,
        resource_only: bool = False,
        include_activity: bool = True,
        restart_workers: bool = False,
        progress_cb: ProgressCallback | None = None,
    ) -> dict[str, Any]:
        """Perform a complete or selective installation of Core, MaaResource, Activity, and ADB."""
        if core_only and resource_only:
            raise MaacpError(
                ErrorCode.SCHEMA_INVALID,
                "--core-only and --resource-only cannot be used together",
                details={"core_only": True, "resource_only": True},
            )

        eff_channel = self._resolve_channel(channel)
        eff_source = self._resolve_source(source)
        self._ensure_no_running_instances()
        self._paths.ensure_base_dirs()

        summary: dict[str, Any] = {
            "ok": True,
            "channel": eff_channel,
            "source": eff_source,
            "installed": {},
        }

        if core_only:
            core_update = await self.update(
                component="core",
                check_only=False,
                channel=eff_channel,
                source=eff_source,
                restart_workers=restart_workers,
                wait=True,
                progress_cb=progress_cb,
            )
            summary["installed"].update(core_update.get("updated", {}))
        elif resource_only:
            res_update = await self.update(
                component="resource",
                check_only=False,
                channel=eff_channel,
                source=eff_source,
                restart_workers=restart_workers,
                wait=True,
                progress_cb=progress_cb,
            )
            summary["installed"].update(res_update.get("updated", {}))
            if include_activity:
                act_update = await self.update(
                    component="activity",
                    check_only=False,
                    channel=eff_channel,
                    source=eff_source,
                    wait=True,
                )
                summary["installed"].update(act_update.get("updated", {}))
        else:
            if include_activity:
                full_update = await self.update(
                    component="all",
                    check_only=False,
                    channel=eff_channel,
                    source=eff_source,
                    restart_workers=restart_workers,
                    wait=True,
                    progress_cb=progress_cb,
                )
                summary["installed"].update(full_update.get("updated", {}))
            else:
                for comp in ("core", "resource"):
                    part = await self.update(
                        component=comp,
                        check_only=False,
                        channel=eff_channel,
                        source=eff_source,
                        restart_workers=restart_workers,
                        wait=True,
                        progress_cb=progress_cb,
                    )
                    summary["installed"].update(part.get("updated", {}))

        if with_adb:
            adb_res = await install_adb_platform_tools(
                self._paths,
                platform_spec=self._platform_spec,
                download_url=self._adb_download_url,
                download_proxy=self._settings.core.download_proxy,
                http_client=self._external_http,
                progress_cb=progress_cb,
                command_runner=self._command_runner,
            )
            summary["installed"]["adb"] = {
                "installed": adb_res.installed,
                "adb_path": str(adb_res.adb_path) if adb_res.adb_path else None,
                "unsupported_platform": adb_res.unsupported_platform,
                "hint": adb_res.hint,
            }

        summary["status"] = self.current_status()
        return summary

    async def rollback(self) -> dict[str, Any]:
        """Swap `core/current.json` and `core/previous.json` atomically.

        Satisfies `InstallerProtocol.rollback`. Refuses when any instance is `Running`.
        """
        self._ensure_no_running_instances()

        async with self._lock:
            file_lock = self._acquire_file_lock()
            try:
                file_lock.acquire(timeout=0.1)
            except Timeout as exc:
                raise MaacpError(
                    ErrorCode.DATA_DIR_LOCKED,
                    "Another installation/update operation is holding the installer lock",
                ) from exc

            try:
                current = read_current_core_manifest(self._paths)
                previous = read_previous_core_manifest(self._paths)
                if previous is None or not previous.get("tag"):
                    raise MaacpError(
                        ErrorCode.CORE_NOT_INSTALLED,
                        "No previous Core version recorded for rollback",
                        hint="Install at least two Core versions before rolling back.",
                    )

                prev_tag = str(previous["tag"])
                prev_rel = str(previous.get("path") or f"versions/{prev_tag}")
                prev_dir = self._paths.core_dir / prev_rel
                if not prev_dir.is_dir():
                    raise MaacpError(
                        ErrorCode.CORE_NOT_INSTALLED,
                        f"Previous Core version directory is missing: {prev_dir}",
                        details={"tag": prev_tag, "path": str(prev_dir)},
                    )

                if current is not None:
                    atomic_write_json(self._paths.core_previous_json, current)
                atomic_write_json(self._paths.core_current_json, previous)
            finally:
                with contextlib.suppress(OSError):
                    file_lock.release()

        await self._notify_core_switched(False)
        from_tag = str(current["tag"]) if current and current.get("tag") else None
        logger.info("Rolled back Core from %s to %s", from_tag, previous["tag"])
        return {
            "ok": True,
            "rolled_back": True,
            "from": from_tag,
            "to": str(previous["tag"]),
            "current": previous,
            "previous": current,
        }

    async def aclose(self) -> None:
        """Cancel any in-flight background update cleanly on shutdown."""
        if self._bg_task is not None and not self._bg_task.done():
            self._bg_task.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await self._bg_task


__all__ = [
    "VALID_CHANNELS",
    "VALID_COMPONENTS",
    "VALID_SOURCES",
    "CoreSwitchedCallback",
    "InstallManager",
    "RunningInstancesCallback",
    "UpdateComponent",
    "UpdatePhase",
    "UpdateProgress",
]
