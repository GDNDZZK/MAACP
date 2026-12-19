# SPDX-License-Identifier: AGPL-3.0-only
"""Data directory layout and path resolution per ARCHITECTURE.md §6.1."""

from __future__ import annotations

import os
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path

from platformdirs import user_data_dir

ENV_MAACP_HOME = "MAACP_HOME"
ENV_MAACP_CORE_DIR = "MAACP_CORE_DIR"
ENV_MAACP_RESOURCE_DIR = "MAACP_RESOURCE_DIR"


def default_maacp_home(env: Mapping[str, str] | None = None) -> Path:
    """Resolve default MAACP_HOME from environment or OS user data dir."""
    environ = os.environ if env is None else env
    raw = environ.get(ENV_MAACP_HOME, "").strip()
    if raw:
        return Path(raw).expanduser().resolve()
    return Path(user_data_dir("maacp", appauthor=False)).resolve()


@dataclass(frozen=True, slots=True)
class Paths:
    """Resolved filesystem paths under `MAACP_HOME` (ARCHITECTURE.md §6.1).

    Supports overriding `home` (via `--data-dir` / `MAACP_HOME`), plus optional
    explicit `core_dir` (`--core-dir` / `MAACP_CORE_DIR`) and `resource_dir`
    (`MAACP_RESOURCE_DIR`) overrides.
    """

    home: Path
    explicit_core_dir: Path | None = None
    explicit_resource_dir: Path | None = None

    @classmethod
    def resolve(
        cls,
        data_dir: str | Path | None = None,
        *,
        core_dir: str | Path | None = None,
        resource_dir: str | Path | None = None,
        env: Mapping[str, str] | None = None,
    ) -> Paths:
        """Build a `Paths` object applying CLI > env > platformdirs precedence."""
        environ = os.environ if env is None else env

        if data_dir is not None and str(data_dir).strip():
            resolved_home = Path(data_dir).expanduser().resolve()
        else:
            resolved_home = default_maacp_home(environ)

        raw_core = (
            str(core_dir).strip()
            if core_dir is not None
            else environ.get(ENV_MAACP_CORE_DIR, "").strip()
        )
        resolved_core = Path(raw_core).expanduser().resolve() if raw_core else None

        raw_res = (
            str(resource_dir).strip()
            if resource_dir is not None
            else environ.get(ENV_MAACP_RESOURCE_DIR, "").strip()
        )
        resolved_res = Path(raw_res).expanduser().resolve() if raw_res else None

        return cls(
            home=resolved_home,
            explicit_core_dir=resolved_core,
            explicit_resource_dir=resolved_res,
        )

    # Top-level config
    @property
    def config_file(self) -> Path:
        return self.home / "config.toml"

    # Runtime files
    @property
    def run_dir(self) -> Path:
        return self.home / "run"

    @property
    def server_lock(self) -> Path:
        return self.run_dir / "server.lock"

    @property
    def daemon_json(self) -> Path:
        return self.run_dir / "daemon.json"

    @property
    def daemon_pid(self) -> Path:
        return self.run_dir / "daemon.pid"

    @property
    def token_file(self) -> Path:
        return self.run_dir / "token"

    @property
    def ipc_dir(self) -> Path:
        return self.run_dir / "ipc"

    # Logs
    @property
    def logs_dir(self) -> Path:
        return self.home / "logs"

    @property
    def daemon_log(self) -> Path:
        return self.logs_dir / "daemon.log"

    @property
    def daemon_stdout_log(self) -> Path:
        return self.logs_dir / "daemon.stdout.log"

    def worker_log(self, instance_id: str) -> Path:
        return self.logs_dir / f"worker-{instance_id}.log"

    # Core packages
    @property
    def core_dir(self) -> Path:
        return self.home / "core"

    @property
    def core_current_json(self) -> Path:
        return self.core_dir / "current.json"

    @property
    def core_previous_json(self) -> Path:
        return self.core_dir / "previous.json"

    @property
    def core_versions_dir(self) -> Path:
        return self.core_dir / "versions"

    @property
    def core_staging_dir(self) -> Path:
        return self.core_dir / ".staging"

    def core_version_dir(self, tag: str) -> Path:
        return self.core_versions_dir / tag

    def core_version_lib_dir(self, tag: str) -> Path:
        return self.core_version_dir(tag) / "lib"

    def core_version_resource_dir(self, tag: str) -> Path:
        return self.core_version_dir(tag) / "resource"

    def core_version_schemas_dir(self, tag: str) -> Path:
        return self.core_version_dir(tag) / "schemas"

    # MaaResource hot-update overlay
    @property
    def resource_overlay_dir(self) -> Path:
        return self.home / "resource-overlay"

    @property
    def resource_overlay_current_json(self) -> Path:
        return self.resource_overlay_dir / "current.json"

    def resource_overlay_sha_dir(self, sha: str) -> Path:
        return self.resource_overlay_dir / sha

    # Activity data
    @property
    def activity_dir(self) -> Path:
        return self.home / "activity"

    @property
    def stage_activity_json(self) -> Path:
        return self.activity_dir / "StageActivityV2.json"

    @property
    def stage_activity_etag(self) -> Path:
        return self.activity_dir / "StageActivityV2.json.etag"

    @property
    def activity_overlay_dir(self) -> Path:
        return self.activity_dir / "overlay"

    @property
    def activity_tasks_json(self) -> Path:
        return self.activity_overlay_dir / "resource" / "tasks.json"

    # MaaCore user directories (AsstSetUserDir)
    @property
    def core_user_root(self) -> Path:
        return self.home / "core-user"

    def core_user_dir(self, instance_id: str) -> Path:
        return self.core_user_root / instance_id

    def core_asst_log(self, instance_id: str) -> Path:
        return self.core_user_dir(instance_id) / "debug" / "asst.log"

    # Data, SQLite, blobs, runs, temp files
    @property
    def data_dir(self) -> Path:
        return self.home / "data"

    @property
    def db_file(self) -> Path:
        return self.data_dir / "maacp.sqlite3"

    @property
    def blobs_dir(self) -> Path:
        return self.data_dir / "blobs"

    def blob_kind_dir(self, kind: str) -> Path:
        return self.blobs_dir / kind

    def blob_path(self, kind: str, ref: str, ext: str = ".json") -> Path:
        suffix = ext if ext.startswith(".") or ext == "" else f".{ext}"
        return self.blob_kind_dir(kind) / f"{ref}{suffix}"

    @property
    def runs_dir(self) -> Path:
        return self.data_dir / "runs"

    def run_record_dir(self, run_id: str) -> Path:
        return self.runs_dir / run_id

    @property
    def files_dir(self) -> Path:
        return self.data_dir / "files"

    # Caches, exports, bundled tools
    @property
    def cache_dir(self) -> Path:
        return self.home / "cache"

    @property
    def prts_cache_dir(self) -> Path:
        return self.cache_dir / "prts"

    @property
    def exports_dir(self) -> Path:
        return self.home / "exports"

    @property
    def tools_dir(self) -> Path:
        return self.home / "tools"

    @property
    def platform_tools_dir(self) -> Path:
        return self.tools_dir / "platform-tools"

    def ensure_base_dirs(self) -> None:
        """Create all standard directories under `MAACP_HOME` idempotently."""
        dirs = (
            self.home,
            self.run_dir,
            self.ipc_dir,
            self.logs_dir,
            self.core_dir,
            self.core_versions_dir,
            self.resource_overlay_dir,
            self.activity_dir,
            self.activity_overlay_dir / "resource",
            self.core_user_root,
            self.data_dir,
            self.blobs_dir,
            self.runs_dir,
            self.files_dir,
            self.cache_dir,
            self.prts_cache_dir,
            self.exports_dir,
            self.tools_dir,
        )
        for directory in dirs:
            directory.mkdir(parents=True, exist_ok=True)


__all__ = [
    "ENV_MAACP_CORE_DIR",
    "ENV_MAACP_HOME",
    "ENV_MAACP_RESOURCE_DIR",
    "Paths",
    "default_maacp_home",
]
