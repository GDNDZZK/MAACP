# SPDX-License-Identifier: AGPL-3.0-only
"""Configuration schema and multi-source loader (TOML + env + CLI).

Strictly aligned with ARCHITECTURE.md §6.2.
Precedence (highest to lowest): CLI overrides > environment variables > config.toml > defaults.
"""

from __future__ import annotations

import json
import os
import tomllib
from collections.abc import Mapping
from pathlib import Path
from typing import Any, Literal

import tomli_w
from pydantic import BaseModel, ConfigDict, Field, ValidationError

from maacp.errors import ErrorCode, MaacpError
from maacp.paths import ENV_MAACP_CORE_DIR, ENV_MAACP_RESOURCE_DIR, Paths
from maacp.util.atomic import atomic_write_text

ClientType = Literal["Official", "Bilibili", "txwy", "YoStarEN", "YoStarJP", "YoStarKR"]
TouchMode = Literal["minitouch", "maatouch", "adb", "MacPlayTools", "MaaFwAdb", "MumuExtras"]
LogLevel = Literal["DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"]
ServeMode = Literal["auto", "proxy", "standalone"]
CoreChannel = Literal["stable", "beta"]
CoreSource = Literal["github", "mirrorchyan"]
ImageFormat = Literal["jpeg", "png"]

SENSITIVE_CONFIG_PATHS: frozenset[str] = frozenset({"mirrorchyan.cdk"})


class DaemonConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")

    host: str = "127.0.0.1"
    port: int = Field(default=52790, ge=0, le=65535)
    allow_remote: bool = False
    allowed_hosts: list[str] = Field(default_factory=list)
    shutdown_timeout_s: float = Field(default=30.0, gt=0)
    log_level: LogLevel = "INFO"


class ServeConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")

    mode: ServeMode = "auto"
    autostart_daemon: bool = True


class CoreConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")

    channel: CoreChannel = "stable"
    source: CoreSource = "github"
    github_api: str = "https://api.github.com"
    download_proxy: str = ""
    dir: str = ""
    ocr: str = "cpu"
    auto_update_check: bool = False


class MirrorchyanConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")

    cdk: str = ""


class AdbConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")

    path: str = ""
    kill_adb_on_exit: bool = False


class InstanceDefaultsConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")

    touch_mode: TouchMode = "maatouch"
    config: str = "General"
    client_type: ClientType = "Official"
    deployment_with_pause: bool = False
    adb_lite: bool = False
    auto_reconnect: bool = True


class PrtsTtlConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")

    query: int = Field(default=300, ge=0)
    get: int = Field(default=86400, ge=0)
    set: int = Field(default=3600, ge=0)
    levels: int = Field(default=86400, ge=0)
    recommendations: int = Field(default=3600, ge=0)
    comments: int = Field(default=300, ge=0)
    user: int = Field(default=3600, ge=0)


class PrtsConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")

    api_base: str = "https://prts.maa.plus"
    site_base: str = "https://prts.plus"
    rps: float = Field(default=2.0, gt=0)
    ttl: PrtsTtlConfig = Field(default_factory=PrtsTtlConfig)


class RunsConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")

    retain_count: int = Field(default=200, ge=1)
    retain_days: int = Field(default=7, ge=1)


class ScreenshotConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")

    max_side: int = Field(default=1280, ge=320, le=2560)
    format: ImageFormat = "jpeg"
    quality: int = Field(default=80, ge=1, le=100)


class RefsConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")

    copilot_ttl_days: int = Field(default=7, ge=1)
    box_keep_per_device: int = Field(default=20, ge=1)


def _deep_merge(base: dict[str, Any], overlay: Mapping[str, Any]) -> dict[str, Any]:
    """Deep-merge nested dicts; non-dict values (including lists) replace."""
    merged: dict[str, Any] = dict(base)
    for key, value in overlay.items():
        if isinstance(value, Mapping) and isinstance(merged.get(key), dict):
            merged[key] = _deep_merge(merged[key], value)
        else:
            merged[key] = value
    return merged


def _set_nested(target: dict[str, Any], parts: list[str], value: Any) -> None:
    cur = target
    for part in parts[:-1]:
        nxt = cur.get(part)
        if not isinstance(nxt, dict):
            nxt = {}
            cur[part] = nxt
        cur = nxt
    cur[parts[-1]] = value


def _parse_env_value(raw: str, *, key_path: str) -> Any:
    """Parse an environment variable string into an appropriate Python value."""
    stripped = raw.strip()
    # String-only keys (e.g., CDK, paths, URLs) should not be coerced to int/bool
    if key_path in {
        "mirrorchyan.cdk",
        "core.dir",
        "core.github_api",
        "core.download_proxy",
        "core.ocr",
        "adb.path",
        "daemon.host",
        "prts.api_base",
        "prts.site_base",
        "instance_defaults.config",
    }:
        return raw

    if key_path == "daemon.allowed_hosts":
        if stripped.startswith("["):
            return json.loads(stripped)
        if not stripped:
            return []
        return [item.strip() for item in stripped.split(",") if item.strip()]

    lower = stripped.lower()
    if lower in {"true", "1", "yes", "on"} and key_path in {
        "daemon.allow_remote",
        "serve.autostart_daemon",
        "core.auto_update_check",
        "adb.kill_adb_on_exit",
        "instance_defaults.deployment_with_pause",
        "instance_defaults.adb_lite",
        "instance_defaults.auto_reconnect",
    }:
        return True
    if lower in {"false", "0", "no", "off"} and key_path in {
        "daemon.allow_remote",
        "serve.autostart_daemon",
        "core.auto_update_check",
        "adb.kill_adb_on_exit",
        "instance_defaults.deployment_with_pause",
        "instance_defaults.adb_lite",
        "instance_defaults.auto_reconnect",
    }:
        return False

    if key_path == "daemon.log_level":
        return stripped.upper()

    # Numeric or JSON literal fallback
    try:
        return json.loads(stripped)
    except json.JSONDecodeError:
        return raw


def _extract_env_overrides(env: Mapping[str, str]) -> dict[str, Any]:
    """Extract `MAACP_<SECTION>__<KEY>` and documented shorthand env vars."""
    overrides: dict[str, Any] = {}

    # Shorthand env variables documented in ARCHITECTURE.md §5.3 & §6.1
    if raw_core := env.get(ENV_MAACP_CORE_DIR, "").strip():
        _set_nested(overrides, ["core", "dir"], raw_core)
    if raw_adb := env.get("MAACP_ADB", "").strip():
        _set_nested(overrides, ["adb", "path"], raw_adb)

    prefix = "MAACP_"
    valid_sections = {
        "daemon",
        "serve",
        "core",
        "mirrorchyan",
        "adb",
        "instance_defaults",
        "prts",
        "runs",
        "screenshot",
        "refs",
    }

    for env_key, env_val in env.items():
        if not env_key.startswith(prefix) or "__" not in env_key:
            continue
        remainder = env_key[len(prefix) :]
        parts = [p.lower() for p in remainder.split("__") if p]
        if len(parts) < 2 or parts[0] not in valid_sections:
            continue
        key_path = ".".join(parts)
        parsed = _parse_env_value(env_val, key_path=key_path)
        _set_nested(overrides, parts, parsed)

    return overrides


def _normalize_overrides(overrides: Mapping[str, Any]) -> dict[str, Any]:
    """Accept both nested dicts and dotted keys (e.g. `{'daemon.port': 1234}`)."""
    result: dict[str, Any] = {}
    for key, value in overrides.items():
        if value is None:
            continue
        if "." in key:
            _set_nested(result, key.split("."), value)
        elif isinstance(value, Mapping):
            existing = result.get(key)
            if isinstance(existing, dict):
                result[key] = _deep_merge(existing, value)
            else:
                result[key] = _normalize_overrides(value)
        else:
            result[key] = value
    return result


class Settings(BaseModel):
    """Complete MAACP configuration model (ARCHITECTURE.md §6.2)."""

    model_config = ConfigDict(extra="forbid")

    daemon: DaemonConfig = Field(default_factory=DaemonConfig)
    serve: ServeConfig = Field(default_factory=ServeConfig)
    core: CoreConfig = Field(default_factory=CoreConfig)
    mirrorchyan: MirrorchyanConfig = Field(default_factory=MirrorchyanConfig)
    adb: AdbConfig = Field(default_factory=AdbConfig)
    instance_defaults: InstanceDefaultsConfig = Field(default_factory=InstanceDefaultsConfig)
    prts: PrtsConfig = Field(default_factory=PrtsConfig)
    runs: RunsConfig = Field(default_factory=RunsConfig)
    screenshot: ScreenshotConfig = Field(default_factory=ScreenshotConfig)
    refs: RefsConfig = Field(default_factory=RefsConfig)

    # Runtime-only fields (not serialized into config.toml)
    data_dir: Path | None = Field(default=None, exclude=True)
    resource_dir: Path | None = Field(default=None, exclude=True)

    @property
    def paths(self) -> Paths:
        """Return the resolved `Paths` object for this Settings instance."""
        return Paths.resolve(
            data_dir=self.data_dir,
            core_dir=self.core.dir or None,
            resource_dir=self.resource_dir,
        )

    @classmethod
    def load(
        cls,
        *,
        data_dir: str | Path | None = None,
        config_file: str | Path | None = None,
        env: Mapping[str, str] | None = None,
        cli_overrides: Mapping[str, Any] | None = None,
    ) -> Settings:
        """Load configuration merging defaults < config.toml < env < CLI."""
        environ = os.environ if env is None else env
        resolved_paths = Paths.resolve(data_dir=data_dir, env=environ)
        cfg_path = (
            Path(config_file).expanduser().resolve()
            if config_file is not None
            else resolved_paths.config_file
        )

        merged: dict[str, Any] = {}
        if cfg_path.is_file():
            try:
                with cfg_path.open("rb") as fh:
                    toml_data = tomllib.load(fh)
            except (OSError, tomllib.TOMLDecodeError) as exc:
                raise MaacpError(
                    ErrorCode.SCHEMA_INVALID,
                    f"Failed to parse config file {cfg_path}: {exc}",
                    details={"path": str(cfg_path)},
                ) from exc
            merged = _deep_merge(merged, toml_data)

        env_overrides = _extract_env_overrides(environ)
        if env_overrides:
            merged = _deep_merge(merged, env_overrides)

        if cli_overrides:
            normalized_cli = _normalize_overrides(cli_overrides)
            merged = _deep_merge(merged, normalized_cli)

        raw_res_dir = environ.get(ENV_MAACP_RESOURCE_DIR, "").strip()
        resource_dir = Path(raw_res_dir).expanduser().resolve() if raw_res_dir else None

        try:
            return cls.model_validate(
                {
                    **merged,
                    "data_dir": resolved_paths.home,
                    "resource_dir": resource_dir,
                }
            )
        except ValidationError as exc:
            errors = [
                {
                    "pointer": "/" + "/".join(str(p) for p in err["loc"]),
                    "message": err["msg"],
                }
                for err in exc.errors()
            ]
            raise MaacpError(
                ErrorCode.SCHEMA_INVALID,
                "Invalid MAACP configuration",
                details={"errors": errors},
            ) from exc

    def to_toml_dict(self) -> dict[str, Any]:
        """Export configuration sections as a TOML-serializable dictionary."""
        return self.model_dump(mode="python")

    def to_redacted_dict(self) -> dict[str, Any]:
        """Export configuration with sensitive fields masked as `***`."""
        data = self.to_toml_dict()
        if data.get("mirrorchyan", {}).get("cdk"):
            data["mirrorchyan"]["cdk"] = "***"
        return data

    def save_toml(self, path: Path | None = None) -> Path:
        """Atomically persist configuration to `config.toml`."""
        target = path or self.paths.config_file
        content = tomli_w.dumps(self.to_toml_dict())
        atomic_write_text(target, content)
        return target

    def get_value(self, dotted_key: str) -> Any:
        """Retrieve a setting value by dotted path (e.g. `daemon.port`)."""
        parts = dotted_key.split(".")
        cur: Any = self.to_toml_dict()
        for part in parts:
            if not isinstance(cur, dict) or part not in cur:
                raise MaacpError(
                    ErrorCode.SCHEMA_INVALID,
                    f"Unknown configuration key: {dotted_key}",
                    details={"key": dotted_key},
                )
            cur = cur[part]
        return cur

    def with_updated_value(self, dotted_key: str, value: Any) -> Settings:
        """Return a validated copy of `Settings` with `dotted_key` updated."""
        parts = dotted_key.split(".")
        data = self.to_toml_dict()
        _set_nested(data, parts, value)
        try:
            return Settings.model_validate(
                {
                    **data,
                    "data_dir": self.data_dir,
                    "resource_dir": self.resource_dir,
                }
            )
        except ValidationError as exc:
            errors = [
                {
                    "pointer": "/" + "/".join(str(p) for p in err["loc"]),
                    "message": err["msg"],
                }
                for err in exc.errors()
            ]
            raise MaacpError(
                ErrorCode.SCHEMA_INVALID,
                f"Invalid value for configuration key {dotted_key}",
                details={"key": dotted_key, "errors": errors},
            ) from exc


__all__ = [
    "SENSITIVE_CONFIG_PATHS",
    "AdbConfig",
    "ClientType",
    "CoreChannel",
    "CoreConfig",
    "CoreSource",
    "DaemonConfig",
    "ImageFormat",
    "InstanceDefaultsConfig",
    "LogLevel",
    "MirrorchyanConfig",
    "PrtsConfig",
    "PrtsTtlConfig",
    "RefsConfig",
    "RunsConfig",
    "ScreenshotConfig",
    "ServeConfig",
    "ServeMode",
    "Settings",
    "TouchMode",
]
