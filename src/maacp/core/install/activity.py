# SPDX-License-Identifier: AGPL-3.0-only
"""Activity stage data (`StageActivityV2.json` & `tasks.json`) fetcher with ETag caching.

Implements ARCHITECTURE.md §7.3.
"""

from __future__ import annotations

import json
import logging
from dataclasses import dataclass
from datetime import timedelta
from pathlib import Path
from typing import Any

import httpx

from maacp._version import USER_AGENT
from maacp.errors import ErrorCode, MaacpError
from maacp.logging_setup import redact_text
from maacp.paths import Paths
from maacp.util.atomic import atomic_write_bytes, atomic_write_json, atomic_write_text
from maacp.util.platform import parse_iso_utc, utc_now, utc_now_iso

logger = logging.getLogger("maacp.installer.activity")

DEFAULT_STAGE_ACTIVITY_URL = (
    "https://api.maa.plus/MaaAssistantArknights/api/gui/StageActivityV2.json"
)
DEFAULT_ACTIVITY_TASKS_URL = (
    "https://api.maa.plus/MaaAssistantArknights/api/resource/tasks.json"
)
DEFAULT_STALE_AFTER_HOURS = 6.0


@dataclass(frozen=True, slots=True)
class ActivityFileResult:
    """Outcome of fetching a single conditional-cached activity JSON file."""

    path: Path
    updated: bool
    not_modified: bool
    etag: str | None
    bytes_written: int


@dataclass(frozen=True, slots=True)
class ActivityUpdateResult:
    """Combined outcome of refreshing `StageActivityV2.json` and `tasks.json`."""

    stage_activity: ActivityFileResult
    tasks: ActivityFileResult
    updated_at: str
    checked_at: str

    @property
    def any_updated(self) -> bool:
        return self.stage_activity.updated or self.tasks.updated


def _activity_meta_path(paths: Paths) -> Path:
    return paths.activity_dir / "meta.json"


def _tasks_etag_path(paths: Paths) -> Path:
    return paths.activity_dir / "tasks.json.etag"


def _read_etag(etag_path: Path) -> str | None:
    if not etag_path.is_file():
        return None
    try:
        value = etag_path.read_text(encoding="utf-8").strip()
        return value or None
    except OSError:
        return None


def _read_meta(paths: Paths) -> dict[str, Any]:
    meta_path = _activity_meta_path(paths)
    if not meta_path.is_file():
        return {}
    try:
        data = json.loads(meta_path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


async def _fetch_conditional_json(
    client: httpx.AsyncClient,
    url: str,
    dest_path: Path,
    etag_path: Path,
) -> ActivityFileResult:
    headers: dict[str, str] = {
        "User-Agent": USER_AGENT,
        "Accept": "application/json",
    }
    saved_etag = _read_etag(etag_path) if dest_path.is_file() else None
    if saved_etag:
        headers["If-None-Match"] = saved_etag

    try:
        response = await client.get(url, headers=headers)
    except httpx.TimeoutException as exc:
        raise MaacpError(
            ErrorCode.TIMEOUT,
            f"Timed out fetching activity data from {redact_text(url)}: {exc}",
            details={"url": redact_text(url)},
        ) from exc
    except httpx.HTTPError as exc:
        raise MaacpError(
            ErrorCode.NETWORK_ERROR,
            f"Network error fetching activity data from {redact_text(url)}: {exc}",
            details={"url": redact_text(url)},
        ) from exc

    if response.status_code == 304:
        logger.debug("Activity file %s not modified (304)", dest_path.name)
        new_etag = response.headers.get("ETag") or saved_etag
        if new_etag and new_etag != saved_etag:
            atomic_write_text(etag_path, new_etag + "\n")
        return ActivityFileResult(
            path=dest_path,
            updated=False,
            not_modified=True,
            etag=new_etag,
            bytes_written=0,
        )

    if response.status_code == 404:
        raise MaacpError(
            ErrorCode.UPSTREAM_NOT_FOUND,
            f"Activity endpoint returned 404: {redact_text(url)}",
            details={"status": 404, "url": redact_text(url)},
        )
    if response.status_code >= 400:
        raise MaacpError(
            ErrorCode.UPSTREAM_ERROR,
            f"Activity endpoint returned HTTP {response.status_code}: {redact_text(url)}",
            details={"status": response.status_code, "url": redact_text(url)},
        )

    raw = response.content
    try:
        json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, ValueError) as exc:
        raise MaacpError(
            ErrorCode.UPSTREAM_ERROR,
            f"Invalid JSON received from activity endpoint {redact_text(url)}: {exc}",
            details={"url": redact_text(url)},
        ) from exc

    atomic_write_bytes(dest_path, raw)
    new_etag = response.headers.get("ETag")
    if new_etag:
        atomic_write_text(etag_path, new_etag.strip() + "\n")

    logger.info("Updated activity file %s (%d bytes)", dest_path.name, len(raw))
    return ActivityFileResult(
        path=dest_path,
        updated=True,
        not_modified=False,
        etag=new_etag.strip() if new_etag else None,
        bytes_written=len(raw),
    )


async def update_activity_data(
    paths: Paths,
    *,
    stage_activity_url: str = DEFAULT_STAGE_ACTIVITY_URL,
    activity_tasks_url: str = DEFAULT_ACTIVITY_TASKS_URL,
    http_client: httpx.AsyncClient | None = None,
    timeout_s: float = 30.0,
) -> ActivityUpdateResult:
    """Refresh `StageActivityV2.json` and `activity/overlay/resource/tasks.json` using ETag."""
    paths.activity_dir.mkdir(parents=True, exist_ok=True)
    paths.activity_tasks_json.parent.mkdir(parents=True, exist_ok=True)

    owns_client = http_client is None
    client = http_client or httpx.AsyncClient(
        timeout=httpx.Timeout(timeout_s),
        follow_redirects=True,
    )
    try:
        stage_res = await _fetch_conditional_json(
            client,
            stage_activity_url,
            paths.stage_activity_json,
            paths.stage_activity_etag,
        )
        tasks_res = await _fetch_conditional_json(
            client,
            activity_tasks_url,
            paths.activity_tasks_json,
            _tasks_etag_path(paths),
        )
    finally:
        if owns_client:
            await client.aclose()

    now_iso = utc_now_iso()
    prev_meta = _read_meta(paths)
    prev_updated_at = str(prev_meta["updated_at"]) if prev_meta.get("updated_at") else None
    updated_at = (
        now_iso
        if (stage_res.updated or tasks_res.updated or prev_updated_at is None)
        else prev_updated_at
    )

    meta = {
        "updated_at": updated_at,
        "checked_at": now_iso,
        "stage_activity_etag": stage_res.etag,
        "tasks_etag": tasks_res.etag,
    }
    atomic_write_json(_activity_meta_path(paths), meta)

    return ActivityUpdateResult(
        stage_activity=stage_res,
        tasks=tasks_res,
        updated_at=updated_at,
        checked_at=now_iso,
    )


def get_activity_status(
    paths: Paths,
    *,
    stale_after_hours: float = DEFAULT_STALE_AFTER_HOURS,
) -> dict[str, Any]:
    """Return current activity data freshness status (ARCHITECTURE.md §7.3)."""
    meta = _read_meta(paths)
    stage_exists = paths.stage_activity_json.is_file()
    tasks_exists = paths.activity_tasks_json.is_file()

    updated_at = str(meta["updated_at"]) if meta.get("updated_at") else None
    checked_at = str(meta["checked_at"]) if meta.get("checked_at") else updated_at

    stale = True
    if stage_exists and checked_at:
        try:
            last_dt = parse_iso_utc(checked_at)
            stale = (utc_now() - last_dt) > timedelta(hours=stale_after_hours)
        except ValueError:
            stale = True

    return {
        "updated_at": updated_at,
        "checked_at": checked_at,
        "stale": stale,
        "stage_activity_exists": stage_exists,
        "tasks_exists": tasks_exists,
    }


__all__ = [
    "DEFAULT_ACTIVITY_TASKS_URL",
    "DEFAULT_STAGE_ACTIVITY_URL",
    "DEFAULT_STALE_AFTER_HOURS",
    "ActivityFileResult",
    "ActivityUpdateResult",
    "get_activity_status",
    "update_activity_data",
]
