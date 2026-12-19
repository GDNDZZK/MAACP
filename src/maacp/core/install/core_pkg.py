# SPDX-License-Identifier: AGPL-3.0-only
"""MAA Core package download, selective extraction, schema fetch, and isolated self-test."""

from __future__ import annotations

import asyncio
import inspect
import json
import logging
import os
import shutil
import subprocess
import sys
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import httpx

from maacp.core.install.download import ProgressCallback, download_file
from maacp.core.install.extract import (
    CommandRunner,
    codesign_macos_libs,
    extract_core_archive,
)
from maacp.core.install.github import (
    MAA_CORE_REPO,
    GitHubClient,
    ReleaseChannel,
)
from maacp.core.install.mirrorchyan import (
    MIRRORCHYAN_MAA_CORE_ID,
    MirrorchyanClient,
)
from maacp.core.install.platform import PlatformAssetSpec, resolve_platform_spec
from maacp.errors import ErrorCode, MaacpError
from maacp.paths import Paths
from maacp.util.atomic import atomic_write_bytes
from maacp.util.proc import subprocess_no_window_kwargs
from maacp.vendor import vendor_schema_path

logger = logging.getLogger("maacp.installer.core_pkg")

CORE_SCHEMA_FILES: tuple[tuple[str, str], ...] = (
    ("docs/maa-infra.schema.json", "maa-infra.schema.json"),
    ("docs/maa_tasks_schema.json", "maa_tasks_schema.json"),
)

SelfTestCallback = Callable[[Path], Awaitable[str | None] | str | None]
PhaseCallback = Callable[[str], None]

# Isolated self-test script executed in a fresh Python subprocess so dynamic library
# search paths take effect and C++ load failures cannot crash the main process.
_SELFTEST_SCRIPT = """
import ctypes
import json
import os
import sys
from pathlib import Path

lib_dir = Path(os.environ["MAACP_CORE_DIR"]).resolve()
lib_name = os.environ["MAACP_CORE_LIB_NAME"]
lib_path = lib_dir / lib_name

if not lib_path.is_file():
    print(json.dumps({"ok": False, "error": f"Library file not found: {lib_path}"}))
    sys.exit(2)

# Prefer W1 loader if available, otherwise fall back to direct ctypes loading.
try:
    from maacp.core.loader import load_core  # type: ignore
    core_lib = load_core(lib_dir)
    version = None
    get_ver = getattr(core_lib, "get_version", None)
    if callable(get_ver):
        version = get_ver()
    else:
        raw_lib = getattr(core_lib, "lib", core_lib)
        fn = getattr(raw_lib, "AsstGetVersion", None)
        if fn is not None:
            fn.restype = ctypes.c_char_p
            raw = fn()
            version = raw.decode("utf-8", errors="replace") if raw else None
    print(json.dumps({"ok": True, "version": version}))
    sys.exit(0)
except ImportError:
    pass
except Exception as exc:
    print(json.dumps({"ok": False, "error": str(exc)}))
    sys.exit(3)

try:
    if sys.platform == "win32":
        if hasattr(os, "add_dll_directory"):
            os.add_dll_directory(str(lib_dir))
        ctypes.windll.kernel32.SetDllDirectoryW(str(lib_dir))
        handle = ctypes.WinDLL(str(lib_path), winmode=0x8)
    else:
        handle = ctypes.CDLL(str(lib_path), mode=ctypes.RTLD_GLOBAL)

    version = None
    fn = getattr(handle, "AsstGetVersion", None)
    if fn is not None:
        fn.restype = ctypes.c_char_p
        raw = fn()
        version = raw.decode("utf-8", errors="replace") if raw else None
    print(json.dumps({"ok": True, "version": version}))
    sys.exit(0)
except Exception as exc:
    print(json.dumps({"ok": False, "error": str(exc)}))
    sys.exit(4)
""".strip()


@dataclass(frozen=True, slots=True)
class CoreUpdateCheck:
    """Result of checking upstream Core package availability."""

    current: str | None
    latest: str | None
    update_available: bool
    source: str
    channel: str
    asset_name: str | None = None
    download_url: str | None = None
    sha256: str | None = None
    size: int | None = None


@dataclass(frozen=True, slots=True)
class CoreInstallResult:
    """Result of downloading, extracting, and self-testing a Core version."""

    tag: str
    version_dir: Path
    lib_dir: Path
    resource_dir: Path
    schemas_dir: Path
    source: str
    channel: str
    sha256: str
    core_version: str | None
    schemas_source: str

def _reset_dir(path: Path) -> None:
    if path.exists():
        shutil.rmtree(path)
    path.mkdir(parents=True, exist_ok=True)


def _promote_dir(src: Path, dst: Path) -> None:
    dst.parent.mkdir(parents=True, exist_ok=True)
    if dst.exists():
        shutil.rmtree(dst)
    shutil.move(str(src), str(dst))


def _copy_vendored_schema(local_name: str, dest: Path) -> None:
    vendored = vendor_schema_path(local_name)
    atomic_write_bytes(dest, vendored.read_bytes())



def read_current_core_manifest(paths: Paths) -> dict[str, Any] | None:
    """Read `core/current.json` if present and valid JSON, else return None."""
    if not paths.core_current_json.is_file():
        return None
    try:
        data = json.loads(paths.core_current_json.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else None
    except (OSError, ValueError):
        return None


def read_previous_core_manifest(paths: Paths) -> dict[str, Any] | None:
    """Read `core/previous.json` if present and valid JSON, else return None."""
    if not paths.core_previous_json.is_file():
        return None
    try:
        data = json.loads(paths.core_previous_json.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else None
    except (OSError, ValueError):
        return None


def _build_selftest_env(lib_dir: Path, spec: PlatformAssetSpec) -> dict[str, str]:
    env = dict(os.environ)
    lib_str = str(lib_dir.resolve())
    env["MAACP_CORE_DIR"] = lib_str
    env["MAACP_CORE_LIB_NAME"] = spec.maacore_lib_name
    if spec.os_name == "linux":
        prev = env.get("LD_LIBRARY_PATH", "")
        env["LD_LIBRARY_PATH"] = f"{lib_str}:{prev}" if prev else lib_str
    elif spec.os_name == "macos":
        prev = env.get("DYLD_FALLBACK_LIBRARY_PATH", "")
        env["DYLD_FALLBACK_LIBRARY_PATH"] = f"{lib_str}:{prev}" if prev else lib_str
    elif spec.os_name == "windows":
        prev = env.get("PATH", "")
        env["PATH"] = f"{lib_str};{prev}" if prev else lib_str
    return env


def _run_selftest_subprocess(
    lib_dir: Path,
    spec: PlatformAssetSpec,
    *,
    timeout_s: float = 20.0,
) -> tuple[bool, str | None, str]:
    env = _build_selftest_env(lib_dir, spec)
    cmd = [sys.executable, "-c", _SELFTEST_SCRIPT]
    try:
        proc = subprocess.run(
            cmd,
            env=env,
            capture_output=True,
            text=True,
            timeout=timeout_s,
            check=False,
            **subprocess_no_window_kwargs(),
        )
    except subprocess.TimeoutExpired:
        return False, None, f"Core self-test timed out after {timeout_s}s"
    except OSError as exc:
        return False, None, f"Failed to spawn Core self-test subprocess: {exc}"

    stdout_lines = [line.strip() for line in (proc.stdout or "").splitlines() if line.strip()]
    parsed: dict[str, Any] | None = None
    if stdout_lines:
        try:
            candidate = json.loads(stdout_lines[-1])
            if isinstance(candidate, dict):
                parsed = candidate
        except ValueError:
            parsed = None

    if proc.returncode == 0 and parsed and parsed.get("ok") is True:
        ver = parsed.get("version")
        return True, (str(ver) if ver else None), ""

    error_msg = ""
    if parsed and parsed.get("error"):
        error_msg = str(parsed["error"])
    elif proc.stderr:
        error_msg = proc.stderr.strip()[:400]
    else:
        error_msg = f"Self-test process exited with code {proc.returncode}"
    return False, None, error_msg


async def run_core_selftest(
    lib_dir: Path,
    *,
    platform_spec: PlatformAssetSpec | None = None,
    selftest_cb: SelfTestCallback | None = None,
    command_runner: CommandRunner | None = None,
    timeout_s: float = 20.0,
) -> str | None:
    """Verify the extracted MAA Core library can be loaded in isolation.

    Supports an injectable `selftest_cb` for unit/integration tests.
    On macOS, automatically retries once after ad-hoc `codesign --force --sign -`
    if loading fails due to an invalid code signature (ARCHITECTURE.md §4.4).
    """
    spec = platform_spec or resolve_platform_spec()

    if selftest_cb is not None:
        try:
            result = selftest_cb(lib_dir)
            if inspect.isawaitable(result):
                return await result
            return result
        except MaacpError:
            raise
        except Exception as exc:
            raise MaacpError(
                ErrorCode.CORE_LOAD_FAILED,
                f"MAA Core self-test failed: {exc}",
                details={"lib_dir": str(lib_dir)},
            ) from exc

    ok, version, err = await asyncio.to_thread(
        _run_selftest_subprocess,
        lib_dir,
        spec,
        timeout_s=timeout_s,
    )
    if ok:
        return version

    # macOS code-signature retry path per ARCHITECTURE.md §4.4
    lower_err = err.lower()
    if sys.platform == "darwin" and (
        "code signature" in lower_err or "not valid for use in process" in lower_err
    ):
        logger.warning("Core self-test hit macOS signature issue; attempting ad-hoc codesign")
        await asyncio.to_thread(
            codesign_macos_libs, lib_dir, force=True, runner=command_runner
        )
        ok_retry, version_retry, err_retry = await asyncio.to_thread(
            _run_selftest_subprocess,
            lib_dir,
            spec,
            timeout_s=timeout_s,
        )
        if ok_retry:
            return version_retry
        err = err_retry

    raise MaacpError(
        ErrorCode.CORE_LOAD_FAILED,
        f"MAA Core isolated self-test failed: {err}",
        details={
            "lib_dir": str(lib_dir),
            "platform": spec.platform_key,
            "error": err,
        },
        hint="Check system runtime dependencies (glibc / VC++ Redistributable / macOS codesign).",
    )


async def fetch_core_schemas(
    tag: str,
    schemas_dir: Path,
    *,
    github_client: GitHubClient | None = None,
) -> str:
    """Fetch MAA JSON schemas for `tag`, falling back to vendored copies on failure.

    Returns `"upstream"`, `"vendored"`, or `"mixed"`.
    """
    await asyncio.to_thread(schemas_dir.mkdir, parents=True, exist_ok=True)
    upstream_count = 0
    vendored_count = 0

    for repo_rel_path, local_name in CORE_SCHEMA_FILES:
        dest = schemas_dir / local_name
        fetched = False
        if github_client is not None:
            try:
                raw = await github_client.get_raw_file(MAA_CORE_REPO, tag, repo_rel_path)
                # Ensure valid JSON before persisting
                json.loads(raw.decode("utf-8"))
                await asyncio.to_thread(atomic_write_bytes, dest, raw)
                fetched = True
                upstream_count += 1
            except (MaacpError, ValueError, UnicodeDecodeError) as exc:
                logger.warning(
                    "Failed to fetch %s at %s (%s); falling back to vendored copy",
                    local_name,
                    tag,
                    exc,
                )

        if not fetched:
            await asyncio.to_thread(_copy_vendored_schema, local_name, dest)
            vendored_count += 1
    if upstream_count == len(CORE_SCHEMA_FILES):
        return "upstream"
    if vendored_count == len(CORE_SCHEMA_FILES):
        return "vendored"
    return "mixed"


async def check_core_update(
    paths: Paths,
    *,
    channel: ReleaseChannel = "stable",
    source: str = "github",
    platform_spec: PlatformAssetSpec | None = None,
    github_client: GitHubClient | None = None,
    mirrorchyan_client: MirrorchyanClient | None = None,
) -> CoreUpdateCheck:
    """Query upstream for the latest Core release without downloading it."""
    spec = platform_spec or resolve_platform_spec()
    manifest = read_current_core_manifest(paths)
    current_tag = str(manifest["tag"]) if manifest and manifest.get("tag") else None

    if source == "mirrorchyan":
        mc = mirrorchyan_client or MirrorchyanClient()
        rel = await mc.get_latest(
            MIRRORCHYAN_MAA_CORE_ID,
            current_version=current_tag or "",
            channel=channel,
            platform_spec=spec,
            include_platform=True,
        )
        latest_tag = rel.version_name
        return CoreUpdateCheck(
            current=current_tag,
            latest=latest_tag,
            update_available=(current_tag != latest_tag),
            source="mirrorchyan",
            channel=channel,
            asset_name=spec.expected_asset_name(latest_tag),
            download_url=rel.url,
            sha256=rel.sha256,
            size=rel.filesize,
        )

    if source != "github":
        raise MaacpError(
            ErrorCode.SCHEMA_INVALID,
            f"Unsupported Core download source: {source}",
            details={"source": source},
        )

    gh = github_client or GitHubClient()
    release = await gh.get_latest_release(
        MAA_CORE_REPO,
        channel=channel,
        platform_spec=spec,
    )
    asset = release.selected_asset
    return CoreUpdateCheck(
        current=current_tag,
        latest=release.tag,
        update_available=(current_tag != release.tag),
        source="github",
        channel=channel,
        asset_name=asset.name if asset else None,
        download_url=asset.download_url if asset else None,
        sha256=asset.sha256 if asset else None,
        size=asset.size if asset else None,
    )


async def install_core_package(
    paths: Paths,
    *,
    channel: ReleaseChannel = "stable",
    source: str = "github",
    platform_spec: PlatformAssetSpec | None = None,
    github_client: GitHubClient | None = None,
    mirrorchyan_client: MirrorchyanClient | None = None,
    http_client: httpx.AsyncClient | None = None,
    selftest_cb: SelfTestCallback | None = None,
    progress_cb: ProgressCallback | None = None,
    phase_cb: PhaseCallback | None = None,
    command_runner: CommandRunner | None = None,
) -> CoreInstallResult:
    """Download, verify, selectively extract, fetch schemas, and self-test a Core package.

    The version is staged under `core/.staging/<tag>/` and moved into `core/versions/<tag>/`
    only after self-test passes. Does NOT update `core/current.json` (handled atomically
    by `InstallManager`).
    """
    spec = platform_spec or resolve_platform_spec()
    check = await check_core_update(
        paths,
        channel=channel,
        source=source,
        platform_spec=spec,
        github_client=github_client,
        mirrorchyan_client=mirrorchyan_client,
    )

    if not check.latest:
        raise MaacpError(
            ErrorCode.UPSTREAM_NOT_FOUND,
            f"Unable to determine latest Core version from {source} ({channel})",
            details={"source": source, "channel": channel},
        )

    if not check.download_url:
        if source == "mirrorchyan":
            raise MaacpError(
                ErrorCode.UPSTREAM_ERROR,
                f"MirrorChyan did not provide a download URL for Core {check.latest}",
                details={"source": source, "tag": check.latest},
                hint="Configure mirrorchyan.cdk (MAACP_MIRRORCHYAN__CDK) or use --source github.",
            )
        raise MaacpError(
            ErrorCode.UPSTREAM_NOT_FOUND,
            f"No matching release asset for {spec.platform_key} in release {check.latest}",
            details={
                "tag": check.latest,
                "platform": spec.platform_key,
                "expected_pattern": spec.asset_pattern,
            },
        )

    tag = check.latest
    archive_name = check.asset_name or spec.expected_asset_name(tag)
    staging_root = paths.core_staging_dir / tag
    await asyncio.to_thread(staging_root.mkdir, parents=True, exist_ok=True)
    archive_path = staging_root / archive_name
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
        phase_cb("verify")

    await asyncio.to_thread(_reset_dir, extracted_dir)

    if phase_cb:
        phase_cb("extract")

    try:
        extract_result = await asyncio.to_thread(
            extract_core_archive,
            dl_result.path,
            extracted_dir,
            platform_spec=spec,
            command_runner=command_runner,
        )
        if not extract_result.extracted_libs:
            raise MaacpError(
                ErrorCode.CORE_LOAD_FAILED,
                f"No shared libraries extracted for {spec.platform_key} from {archive_name}",
                details={"archive": archive_name, "platform": spec.platform_key},
            )

        schemas_dir = extracted_dir / "schemas"
        schemas_source = await fetch_core_schemas(
            tag,
            schemas_dir,
            github_client=github_client,
        )

        if phase_cb:
            phase_cb("selftest")

        core_version = await run_core_selftest(
            extract_result.lib_dir,
            platform_spec=spec,
            selftest_cb=selftest_cb,
            command_runner=command_runner,
        )

        # Promote staged directory to final version directory
        final_dir = paths.core_version_dir(tag)
        await asyncio.to_thread(_promote_dir, extracted_dir, final_dir)

        return CoreInstallResult(
            tag=tag,
            version_dir=final_dir,
            lib_dir=final_dir / "lib",
            resource_dir=final_dir / "resource",
            schemas_dir=final_dir / "schemas",
            source=source,
            channel=channel,
            sha256=dl_result.sha256,
            core_version=core_version,
            schemas_source=schemas_source,
        )
    finally:
        # Clean up staging dir after promotion/failure (download errors keep .part
        # because they raise before entering this try block).
        await asyncio.to_thread(shutil.rmtree, staging_root, ignore_errors=True)


__all__ = [
    "CORE_SCHEMA_FILES",
    "CoreInstallResult",
    "CoreUpdateCheck",
    "PhaseCallback",
    "SelfTestCallback",
    "check_core_update",
    "fetch_core_schemas",
    "install_core_package",
    "read_current_core_manifest",
    "read_previous_core_manifest",
    "run_core_selftest",
]
