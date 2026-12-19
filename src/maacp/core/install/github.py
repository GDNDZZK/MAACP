# SPDX-License-Identifier: AGPL-3.0-only
"""GitHub Releases, Commits, and raw file client for MAA Core & MaaResource."""

from __future__ import annotations

import logging
import os
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any, Literal

import httpx

from maacp._version import USER_AGENT
from maacp.core.install.platform import (
    PlatformAssetSpec,
    apply_download_proxy,
    resolve_platform_spec,
)
from maacp.errors import ErrorCode, MaacpError

logger = logging.getLogger("maacp.installer.github")

MAA_CORE_REPO = "MaaAssistantArknights/MaaAssistantArknights"
MAA_RESOURCE_REPO = "MaaAssistantArknights/MaaResource"
DEFAULT_GITHUB_API_BASE = "https://api.github.com"
DEFAULT_GITHUB_CODELOAD_BASE = "https://codeload.github.com"
DEFAULT_GITHUB_RAW_BASE = "https://raw.githubusercontent.com"

ReleaseChannel = Literal["stable", "beta", "alpha"]


@dataclass(frozen=True, slots=True)
class ReleaseAsset:
    """Normalized GitHub Release asset metadata."""

    name: str
    download_url: str
    size: int
    sha256: str | None
    content_type: str | None = None


@dataclass(frozen=True, slots=True)
class ReleaseInfo:
    """Normalized GitHub Release metadata."""

    tag: str
    name: str
    prerelease: bool
    draft: bool
    published_at: str | None
    html_url: str | None
    assets: tuple[ReleaseAsset, ...]
    selected_asset: ReleaseAsset | None = None


@dataclass(frozen=True, slots=True)
class CommitInfo:
    """Normalized GitHub branch commit metadata."""

    sha: str
    short_sha: str
    committed_at: str | None
    message: str
    tarball_url: str


def parse_github_digest_sha256(digest: Any) -> str | None:
    """Extract lowercase hex sha256 from GitHub asset `digest` field (e.g. `sha256:...`)."""
    if not isinstance(digest, str):
        return None
    raw = digest.strip()
    if not raw:
        return None
    if ":" in raw:
        algo, hex_value = raw.split(":", 1)
        if algo.strip().lower() != "sha256":
            return None
        candidate = hex_value.strip().lower()
    else:
        candidate = raw.lower()
    if len(candidate) == 64 and all(ch in "0123456789abcdef" for ch in candidate):
        return candidate
    return None


def _parse_asset(raw: Mapping[str, Any], *, download_proxy: str = "") -> ReleaseAsset:
    download_url = str(raw.get("browser_download_url", "")).strip()
    if download_url and download_proxy:
        download_url = apply_download_proxy(download_url, download_proxy)
    size_raw = raw.get("size", 0)
    size = int(size_raw) if isinstance(size_raw, int) else 0
    return ReleaseAsset(
        name=str(raw.get("name", "")),
        download_url=download_url,
        size=size,
        sha256=parse_github_digest_sha256(raw.get("digest")),
        content_type=str(raw["content_type"]) if raw.get("content_type") else None,
    )


def _is_alpha_release(raw: Mapping[str, Any]) -> bool:
    tag = str(raw.get("tag_name", "")).lower()
    name = str(raw.get("name", "")).lower()
    return "alpha" in tag or "alpha" in name


def _select_release_for_channel(
    releases: list[Mapping[str, Any]],
    channel: ReleaseChannel,
) -> Mapping[str, Any] | None:
    non_draft = [r for r in releases if not bool(r.get("draft", False))]
    if not non_draft:
        return None

    if channel == "stable":
        for rel in non_draft:
            if not bool(rel.get("prerelease", False)):
                return rel
        return None

    if channel == "beta":
        # Prefer first non-draft release that is not explicitly an alpha build.
        for rel in non_draft:
            if not _is_alpha_release(rel):
                return rel
        return non_draft[0]

    # channel == "alpha": bleeding edge, first non-draft (including alpha/beta/stable)
    return non_draft[0]


class GitHubClient:
    """Async client for GitHub Releases, Commits, and raw schema files."""

    def __init__(
        self,
        *,
        api_base: str = DEFAULT_GITHUB_API_BASE,
        codeload_base: str = DEFAULT_GITHUB_CODELOAD_BASE,
        raw_base: str = DEFAULT_GITHUB_RAW_BASE,
        token: str | None = None,
        download_proxy: str = "",
        timeout_s: float = 30.0,
        client: httpx.AsyncClient | None = None,
    ) -> None:
        self._api_base = api_base.rstrip("/")
        self._codeload_base = codeload_base.rstrip("/")
        self._raw_base = raw_base.rstrip("/")
        resolved_token = token if token is not None else os.environ.get("GITHUB_TOKEN", "")
        self._token = resolved_token.strip()
        self._download_proxy = download_proxy.strip()
        self._timeout_s = timeout_s
        self._external_client = client
        self._owned_client: httpx.AsyncClient | None = None

    @property
    def has_token(self) -> bool:
        """Whether a GitHub API token is configured (never exposes the token itself)."""
        return bool(self._token)

    def _build_headers(self, *, accept: str = "application/vnd.github+json") -> dict[str, str]:
        headers: dict[str, str] = {
            "User-Agent": USER_AGENT,
            "Accept": accept,
            "X-GitHub-Api-Version": "2022-11-28",
        }
        if self._token:
            headers["Authorization"] = f"Bearer {self._token}"
        return headers

    def _get_client(self) -> httpx.AsyncClient:
        if self._external_client is not None:
            return self._external_client
        if self._owned_client is None:
            self._owned_client = httpx.AsyncClient(
                timeout=httpx.Timeout(self._timeout_s),
                follow_redirects=True,
            )
        return self._owned_client

    async def aclose(self) -> None:
        """Close the internally owned httpx client, if any."""
        if self._owned_client is not None:
            await self._owned_client.aclose()
            self._owned_client = None

    async def __aenter__(self) -> GitHubClient:
        return self

    async def __aexit__(self, *args: Any) -> None:
        await self.aclose()

    def _raise_http_error(self, response: httpx.Response, *, context: str) -> None:
        status = response.status_code
        remaining = response.headers.get("X-RateLimit-Remaining", "")
        body_msg = ""
        try:
            payload = response.json()
            if isinstance(payload, Mapping) and payload.get("message"):
                body_msg = str(payload["message"])
        except ValueError:
            body_msg = response.text[:200]

        if status == 404:
            raise MaacpError(
                ErrorCode.UPSTREAM_NOT_FOUND,
                f"GitHub resource not found while {context}: {body_msg or status}",
                details={"status": status, "context": context},
            )
        if status in (400, 422):
            raise MaacpError(
                ErrorCode.UPSTREAM_BAD_REQUEST,
                f"GitHub rejected request while {context}: {body_msg or status}",
                details={"status": status, "context": context},
            )
        if status == 403 and remaining == "0":
            raise MaacpError(
                ErrorCode.UPSTREAM_ERROR,
                f"GitHub API rate limit exceeded while {context}",
                details={"status": status, "context": context, "rate_limited": True},
                hint="Set GITHUB_TOKEN environment variable or use MirrorChyan source.",
            )
        raise MaacpError(
            ErrorCode.UPSTREAM_ERROR,
            f"GitHub API returned HTTP {status} while {context}: {body_msg}",
            details={"status": status, "context": context},
        )

    async def _request_json(self, url: str, *, context: str) -> Any:
        client = self._get_client()
        try:
            response = await client.get(url, headers=self._build_headers())
        except httpx.TimeoutException as exc:
            raise MaacpError(
                ErrorCode.TIMEOUT,
                f"Timed out contacting GitHub while {context}: {exc}",
                details={"context": context},
            ) from exc
        except httpx.HTTPError as exc:
            raise MaacpError(
                ErrorCode.NETWORK_ERROR,
                f"Network error contacting GitHub while {context}: {exc}",
                details={"context": context},
            ) from exc

        if response.status_code >= 400:
            self._raise_http_error(response, context=context)

        try:
            return response.json()
        except ValueError as exc:
            raise MaacpError(
                ErrorCode.UPSTREAM_ERROR,
                f"Invalid JSON returned by GitHub while {context}",
                details={"context": context},
            ) from exc

    def _to_release_info(
        self,
        raw: Mapping[str, Any],
        *,
        platform_spec: PlatformAssetSpec | None = None,
    ) -> ReleaseInfo:
        tag = str(raw.get("tag_name", "")).strip()
        if not tag:
            raise MaacpError(
                ErrorCode.UPSTREAM_ERROR,
                "GitHub release payload missing tag_name",
            )
        raw_assets = raw.get("assets")
        asset_mappings: list[Mapping[str, Any]] = (
            [a for a in raw_assets if isinstance(a, Mapping)]
            if isinstance(raw_assets, list)
            else []
        )
        parsed_assets = tuple(
            _parse_asset(item, download_proxy=self._download_proxy) for item in asset_mappings
        )

        selected: ReleaseAsset | None = None
        if platform_spec is not None:
            matched = platform_spec.select_asset(asset_mappings, tag=tag)
            if matched is not None:
                selected = _parse_asset(matched, download_proxy=self._download_proxy)

        return ReleaseInfo(
            tag=tag,
            name=str(raw.get("name") or tag),
            prerelease=bool(raw.get("prerelease", False)),
            draft=bool(raw.get("draft", False)),
            published_at=str(raw["published_at"]) if raw.get("published_at") else None,
            html_url=str(raw["html_url"]) if raw.get("html_url") else None,
            assets=parsed_assets,
            selected_asset=selected,
        )

    async def get_latest_release(
        self,
        repo: str = MAA_CORE_REPO,
        *,
        channel: ReleaseChannel = "stable",
        platform_spec: PlatformAssetSpec | None = None,
    ) -> ReleaseInfo:
        """Fetch latest release metadata for `channel` (`stable`, `beta`, `alpha`)."""
        if channel not in ("stable", "beta", "alpha"):
            raise MaacpError(
                ErrorCode.SCHEMA_INVALID,
                f"Unsupported release channel: {channel}",
                details={"channel": channel},
            )
        spec = platform_spec or resolve_platform_spec()

        if channel == "stable":
            url = f"{self._api_base}/repos/{repo}/releases/latest"
            payload = await self._request_json(url, context=f"fetching latest {channel} release")
            if not isinstance(payload, Mapping):
                raise MaacpError(
                    ErrorCode.UPSTREAM_ERROR,
                    "Unexpected GitHub /releases/latest response shape",
                )
            logger.info("Resolved GitHub stable release %s for %s", payload.get("tag_name"), repo)
            return self._to_release_info(payload, platform_spec=spec)

        url = f"{self._api_base}/repos/{repo}/releases?per_page=15"
        payload = await self._request_json(url, context=f"listing {channel} releases")
        if not isinstance(payload, list):
            raise MaacpError(
                ErrorCode.UPSTREAM_ERROR,
                "Unexpected GitHub /releases list response shape",
            )
        candidates = [item for item in payload if isinstance(item, Mapping)]
        chosen = _select_release_for_channel(candidates, channel)
        if chosen is None:
            raise MaacpError(
                ErrorCode.UPSTREAM_NOT_FOUND,
                f"No matching GitHub release found for channel '{channel}' in {repo}",
                details={"repo": repo, "channel": channel},
            )
        logger.info("Resolved GitHub %s release %s for %s", channel, chosen.get("tag_name"), repo)
        return self._to_release_info(chosen, platform_spec=spec)

    async def get_release_by_tag(
        self,
        tag: str,
        repo: str = MAA_CORE_REPO,
        *,
        platform_spec: PlatformAssetSpec | None = None,
    ) -> ReleaseInfo:
        """Fetch a specific GitHub release by exact tag."""
        spec = platform_spec or resolve_platform_spec()
        url = f"{self._api_base}/repos/{repo}/releases/tags/{tag}"
        payload = await self._request_json(url, context=f"fetching release tag {tag}")
        if not isinstance(payload, Mapping):
            raise MaacpError(
                ErrorCode.UPSTREAM_ERROR,
                f"Unexpected GitHub release response for tag {tag}",
            )
        return self._to_release_info(payload, platform_spec=spec)

    async def get_latest_commit(
        self,
        repo: str = MAA_RESOURCE_REPO,
        *,
        branch: str = "main",
    ) -> CommitInfo:
        """Fetch the latest commit metadata for `repo` on `branch`."""
        url = f"{self._api_base}/repos/{repo}/commits/{branch}"
        payload = await self._request_json(url, context=f"fetching {repo}@{branch} commit")
        if not isinstance(payload, Mapping) or not payload.get("sha"):
            raise MaacpError(
                ErrorCode.UPSTREAM_ERROR,
                f"Unexpected GitHub commit payload for {repo}@{branch}",
            )
        sha = str(payload["sha"]).strip()
        raw_commit = payload.get("commit")
        commit_obj: Mapping[str, Any] = raw_commit if isinstance(raw_commit, Mapping) else {}
        raw_committer = commit_obj.get("committer")
        committer: Mapping[str, Any] = raw_committer if isinstance(raw_committer, Mapping) else {}
        committed_at = str(committer["date"]) if committer.get("date") else None
        raw_msg = str(commit_obj.get("message", "")) if commit_obj else ""
        message = raw_msg.splitlines()[0] if raw_msg else ""
        tarball_url = apply_download_proxy(
            f"{self._codeload_base}/{repo}/tar.gz/{sha}",
            self._download_proxy,
        )
        return CommitInfo(
            sha=sha,
            short_sha=sha[:12],
            committed_at=committed_at,
            message=message,
            tarball_url=tarball_url,
        )

    async def get_raw_file(
        self,
        repo: str,
        ref: str,
        file_path: str,
    ) -> bytes:
        """Download a raw text/JSON file from `raw.githubusercontent.com` at `ref`."""
        rel_path = file_path.lstrip("/")
        raw_url = apply_download_proxy(
            f"{self._raw_base}/{repo}/{ref}/{rel_path}",
            self._download_proxy,
        )
        client = self._get_client()
        try:
            response = await client.get(
                raw_url,
                headers=self._build_headers(accept="*/*"),
            )
        except httpx.TimeoutException as exc:
            raise MaacpError(
                ErrorCode.TIMEOUT,
                f"Timed out fetching raw file {rel_path} at {ref}",
                details={"repo": repo, "ref": ref, "path": rel_path},
            ) from exc
        except httpx.HTTPError as exc:
            raise MaacpError(
                ErrorCode.NETWORK_ERROR,
                f"Network error fetching raw file {rel_path} at {ref}: {exc}",
                details={"repo": repo, "ref": ref, "path": rel_path},
            ) from exc

        if response.status_code >= 400:
            self._raise_http_error(response, context=f"fetching raw file {rel_path}")
        return response.content


__all__ = [
    "DEFAULT_GITHUB_API_BASE",
    "DEFAULT_GITHUB_CODELOAD_BASE",
    "DEFAULT_GITHUB_RAW_BASE",
    "MAA_CORE_REPO",
    "MAA_RESOURCE_REPO",
    "CommitInfo",
    "GitHubClient",
    "ReleaseAsset",
    "ReleaseChannel",
    "ReleaseInfo",
    "parse_github_digest_sha256",
]
