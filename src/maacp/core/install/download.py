# SPDX-License-Identifier: AGPL-3.0-only
"""Async streaming downloader with Range resume, progress callbacks, and SHA-256 verification."""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import inspect
import logging
import os
import re
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import httpx

from maacp._version import USER_AGENT
from maacp.errors import ErrorCode, MaacpError
from maacp.logging_setup import redact_text

logger = logging.getLogger("maacp.installer.download")

CHECKSUM_MISMATCH = "CHECKSUM_MISMATCH"
DEFAULT_CHUNK_SIZE = 65_536

ProgressCallback = Callable[[int, int | None], Awaitable[None] | None]

_CONTENT_RANGE_RE = re.compile(r"^bytes\s+(\d+)-(\d+)/(\d+|\*)$", re.IGNORECASE)


class ChecksumMismatchError(MaacpError):
    """Raised when downloaded file SHA-256 (or size) does not match expected digest."""

    def __init__(
        self,
        *,
        expected: str,
        actual: str,
        path: Path,
        url: str | None = None,
    ) -> None:
        details: dict[str, Any] = {
            "reason": CHECKSUM_MISMATCH,
            "expected_sha256": expected,
            "actual_sha256": actual,
            "path": str(path),
        }
        if url:
            details["url"] = redact_text(url)
        super().__init__(
            ErrorCode.UPSTREAM_ERROR,
            f"{CHECKSUM_MISMATCH}: expected SHA-256 {expected}, got {actual}",
            details=details,
            hint=(
                "The downloaded artifact was deleted. "
                "Retry the download or switch download source."
            ),
        )


@dataclass(frozen=True, slots=True)
class DownloadResult:
    """Result of a verified streaming download."""

    path: Path
    bytes_downloaded: int
    total_bytes: int | None
    sha256: str
    resumed: bool
    etag: str | None = None


def compute_file_sha256(path: Path, *, chunk_size: int = DEFAULT_CHUNK_SIZE) -> str:
    """Compute lowercase hexadecimal SHA-256 digest of a file."""
    hasher = hashlib.sha256()
    with path.open("rb") as fh:
        while True:
            chunk = fh.read(chunk_size)
            if not chunk:
                break
            hasher.update(chunk)
    return hasher.hexdigest()


async def _notify_progress(
    cb: ProgressCallback | None,
    bytes_done: int,
    bytes_total: int | None,
) -> None:
    if cb is None:
        return
    res = cb(bytes_done, bytes_total)
    if inspect.isawaitable(res):
        await res


def _parse_content_length(headers: httpx.Headers) -> int | None:
    raw = headers.get("Content-Length")
    if not raw:
        return None
    try:
        val = int(raw.strip())
    except ValueError:
        return None
    return val if val >= 0 else None


def _parse_content_range(headers: httpx.Headers) -> tuple[int, int, int | None] | None:
    raw = headers.get("Content-Range")
    if not raw:
        return None
    match = _CONTENT_RANGE_RE.match(raw.strip())
    if not match:
        return None
    start = int(match.group(1))
    end = int(match.group(2))
    total_raw = match.group(3)
    total = int(total_raw) if total_raw != "*" else None
    return start, end, total


def _normalize_sha256(digest: str | None) -> str | None:
    if not digest:
        return None
    cleaned = digest.strip().lower()
    if cleaned.startswith("sha256:"):
        cleaned = cleaned.split(":", 1)[1].strip()
    return cleaned or None


async def _stream_once(
    client: httpx.AsyncClient,
    url: str,
    part_path: Path,
    *,
    existing_size: int,
    resume: bool,
    headers: Mapping[str, str],
    chunk_size: int,
    progress_cb: ProgressCallback | None,
) -> tuple[int, int | None, bool, str | None, bool]:
    """Perform a single streaming GET request.

    Returns:
        `(bytes_done, total_bytes, resumed, etag, need_restart_full)`
    """
    req_headers = dict(headers)
    if resume and existing_size > 0:
        req_headers["Range"] = f"bytes={existing_size}-"

    try:
        async with client.stream("GET", url, headers=req_headers) as response:
            status = response.status_code

            if status == 416 and resume and existing_size > 0:
                # Existing .part may already be complete or stale; signal caller to handle.
                return existing_size, existing_size, True, response.headers.get("ETag"), True

            if status == 404:
                raise MaacpError(
                    ErrorCode.UPSTREAM_NOT_FOUND,
                    f"Download URL returned 404: {redact_text(url)}",
                    details={"status": 404, "url": redact_text(url)},
                )
            if status in (400, 422):
                raise MaacpError(
                    ErrorCode.UPSTREAM_BAD_REQUEST,
                    f"Download URL rejected request with HTTP {status}: {redact_text(url)}",
                    details={"status": status, "url": redact_text(url)},
                )
            if status >= 400:
                raise MaacpError(
                    ErrorCode.UPSTREAM_ERROR,
                    f"Download failed with HTTP {status}: {redact_text(url)}",
                    details={"status": status, "url": redact_text(url)},
                )

            etag = response.headers.get("ETag")
            content_length = _parse_content_length(response.headers)

            resumed = False
            mode = "wb"
            bytes_done = 0
            total_bytes: int | None = content_length

            if status == 206 and resume and existing_size > 0:
                parsed_range = _parse_content_range(response.headers)
                if parsed_range is not None and parsed_range[0] == existing_size:
                    resumed = True
                    mode = "ab"
                    bytes_done = existing_size
                    range_total = parsed_range[2]
                    if range_total is not None:
                        total_bytes = range_total
                    elif content_length is not None:
                        total_bytes = existing_size + content_length
                else:
                    # Server returned a non-matching Content-Range; restart cleanly.
                    return 0, None, False, etag, True

            await _notify_progress(progress_cb, bytes_done, total_bytes)

            fh = await asyncio.to_thread(part_path.open, mode)
            try:
                async for chunk in response.aiter_bytes(chunk_size=chunk_size):
                    if not chunk:
                        continue
                    await asyncio.to_thread(fh.write, chunk)
                    bytes_done += len(chunk)
                    await _notify_progress(progress_cb, bytes_done, total_bytes)
                await asyncio.to_thread(fh.flush)
            finally:
                await asyncio.to_thread(fh.close)

            return bytes_done, total_bytes, resumed, etag, False
    except httpx.TimeoutException as exc:
        raise MaacpError(
            ErrorCode.TIMEOUT,
            f"Download timed out for {redact_text(url)}: {exc}",
            details={"url": redact_text(url)},
        ) from exc
    except httpx.HTTPError as exc:
        raise MaacpError(
            ErrorCode.NETWORK_ERROR,
            f"Network error during download from {redact_text(url)}: {exc}",
            details={"url": redact_text(url)},
        ) from exc


async def download_file(
    url: str,
    dest: Path,
    *,
    expected_sha256: str | None = None,
    expected_size: int | None = None,
    resume: bool = True,
    headers: Mapping[str, str] | None = None,
    timeout_s: float = 300.0,
    chunk_size: int = DEFAULT_CHUNK_SIZE,
    progress_cb: ProgressCallback | None = None,
    client: httpx.AsyncClient | None = None,
) -> DownloadResult:
    """Download `url` into `dest` using `.part` staging, Range resume, and SHA-256 verification.

    If `expected_sha256` fails verification, the temporary `.part` file is deleted and
    `ChecksumMismatchError` (subclass of `MaacpError` with `CHECKSUM_MISMATCH`) is raised.
    On transient network errors, the `.part` file is preserved so a retry can resume.
    """
    target = Path(dest)
    await asyncio.to_thread(target.parent.mkdir, parents=True, exist_ok=True)
    part_path = target.with_name(f"{target.name}.part")
    norm_expected_sha = _normalize_sha256(expected_sha256)

    req_headers: dict[str, str] = {"User-Agent": USER_AGENT}
    if headers:
        req_headers.update(headers)

    owns_client = client is None
    http_client = client or httpx.AsyncClient(
        timeout=httpx.Timeout(timeout_s, connect=30.0),
        follow_redirects=True,
    )

    try:
        existing_size = part_path.stat().st_size if resume and part_path.is_file() else 0

        # Fast-path: if `.part` already satisfies expected SHA-256, avoid re-downloading.
        if (
            resume
            and existing_size > 0
            and norm_expected_sha is not None
            and (expected_size is None or existing_size == expected_size)
        ):
            existing_sha = await asyncio.to_thread(
                compute_file_sha256, part_path, chunk_size=chunk_size
            )
            if existing_sha == norm_expected_sha:
                await _notify_progress(progress_cb, existing_size, existing_size)
                await asyncio.to_thread(os.replace, part_path, target)
                return DownloadResult(
                    path=target,
                    bytes_downloaded=existing_size,
                    total_bytes=existing_size,
                    sha256=existing_sha,
                    resumed=True,
                )

        _bytes_done, total_bytes, resumed, etag, need_restart = await _stream_once(
            http_client,
            url,
            part_path,
            existing_size=existing_size,
            resume=resume,
            headers=req_headers,
            chunk_size=chunk_size,
            progress_cb=progress_cb,
        )

        if need_restart:
            # Check if 416 happened because existing .part already holds the full file.
            already_valid = False
            if part_path.is_file():
                part_size = part_path.stat().st_size
                if norm_expected_sha is not None:
                    part_sha = await asyncio.to_thread(
                        compute_file_sha256, part_path, chunk_size=chunk_size
                    )
                    if part_sha == norm_expected_sha:
                        already_valid = True
                        total_bytes = part_size
                elif expected_size is not None and part_size == expected_size:
                    already_valid = True
                    total_bytes = part_size

            if not already_valid:
                with contextlib.suppress(OSError):
                    await asyncio.to_thread(part_path.unlink, True)
                _bytes_done, total_bytes, resumed, etag, _ = await _stream_once(
                    http_client,
                    url,
                    part_path,
                    existing_size=0,
                    resume=False,
                    headers=req_headers,
                    chunk_size=chunk_size,
                    progress_cb=progress_cb,
                )

        actual_size = part_path.stat().st_size
        actual_sha = await asyncio.to_thread(
            compute_file_sha256, part_path, chunk_size=chunk_size
        )

        if norm_expected_sha is not None:
            if actual_sha != norm_expected_sha:
                with contextlib.suppress(OSError):
                    await asyncio.to_thread(part_path.unlink, True)
                raise ChecksumMismatchError(
                    expected=norm_expected_sha,
                    actual=actual_sha,
                    path=target,
                    url=url,
                )
        elif expected_size is not None and actual_size != expected_size:
            with contextlib.suppress(OSError):
                await asyncio.to_thread(part_path.unlink, True)
            raise MaacpError(
                ErrorCode.UPSTREAM_ERROR,
                f"SIZE_MISMATCH: expected {expected_size} bytes, got {actual_size} bytes",
                details={
                    "reason": "SIZE_MISMATCH",
                    "expected_size": expected_size,
                    "actual_size": actual_size,
                    "path": str(target),
                },
                hint="The incomplete download was deleted. Retry the download.",
            )

        await asyncio.to_thread(os.replace, part_path, target)
        logger.info(
            "Downloaded %s (%d bytes, resumed=%s, sha256=%s)",
            target.name,
            actual_size,
            resumed,
            actual_sha[:12],
        )
        return DownloadResult(
            path=target,
            bytes_downloaded=actual_size,
            total_bytes=total_bytes if total_bytes is not None else actual_size,
            sha256=actual_sha,
            resumed=resumed,
            etag=etag,
        )
    finally:
        if owns_client:
            await http_client.aclose()


__all__ = [
    "CHECKSUM_MISMATCH",
    "DEFAULT_CHUNK_SIZE",
    "ChecksumMismatchError",
    "DownloadResult",
    "ProgressCallback",
    "compute_file_sha256",
    "download_file",
]
