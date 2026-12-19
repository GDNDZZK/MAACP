# SPDX-License-Identifier: AGPL-3.0-only
"""Live contract tests against GitHub Releases API for MAA Core & MaaResource.

Skipped by default (see `pyproject.toml` addopts). Run explicitly with:
    pytest tests/contract/test_github_live.py -m live_github -v

Verifies:
1. Latest stable MAA Core Release assets match all 6 platform specifications in
   `maacp.core.install.platform` (`linux-x64`, `linux-arm64`, `windows-x64`,
   `windows-arm64`, `macos-arm64`, `macos-x64`).
2. Asset metadata (`browser_download_url`, `size`, and GitHub `digest` sha256)
   is properly parsed by `GitHubClient`.
3. Beta release channel resolution works against real upstream releases.
4. `MaaResource` latest main commit and codeload tarball URL are valid.
5. Upstream release tag serves `docs/maa-infra.schema.json` and `docs/maa_tasks_schema.json`.
"""

from __future__ import annotations

import importlib
import json
import re
from typing import Any

import pytest

# Preload daemon.services before core.install to avoid W5/W8 eager-import cycle.
importlib.import_module("maacp.daemon.services")
from maacp.core.install.github import (  # noqa: E402
    MAA_CORE_REPO,
    MAA_RESOURCE_REPO,
    GitHubClient,
    parse_github_digest_sha256,
)
from maacp.core.install.platform import all_platform_specs, resolve_platform_spec  # noqa: E402

SHA256_HEX_RE = re.compile(r"^[0-9a-f]{64}$")
COMMIT_SHA_RE = re.compile(r"^[0-9a-f]{40}$")


@pytest.mark.live_github
@pytest.mark.asyncio
async def test_maa_latest_stable_release_matches_all_six_platforms() -> None:
    """Verify latest stable MAA Release has matching assets for all 6 supported platforms."""
    specs = all_platform_specs()
    assert len(specs) == 6

    async with GitHubClient() as client:
        release = await client.get_latest_release(MAA_CORE_REPO, channel="stable")

        assert release.tag.startswith("v"), f"Unexpected MAA release tag format: {release.tag!r}"
        assert release.draft is False
        assert release.prerelease is False
        assert len(release.assets) >= 5, (
            f"Expected >= 5 release assets for {release.tag}, got {len(release.assets)}"
        )

        # Fetch raw release JSON to inspect GitHub's `digest` field directly as well
        raw_url = f"{client._api_base}/repos/{MAA_CORE_REPO}/releases/tags/{release.tag}"
        raw_payload = await client._request_json(
            raw_url,
            context=f"inspecting raw release assets for {release.tag}",
        )
        assert isinstance(raw_payload, dict)
        raw_assets = raw_payload.get("assets", [])
        assert isinstance(raw_assets, list)

    asset_by_name = {asset.name: asset for asset in release.assets}
    raw_by_name: dict[str, dict[str, Any]] = {
        str(item["name"]): item
        for item in raw_assets
        if isinstance(item, dict) and isinstance(item.get("name"), str)
    }

    unmatched_platforms: list[str] = []
    for (os_name, arch), spec in specs.items():
        matched_raw = spec.select_asset(raw_assets, tag=release.tag)
        if matched_raw is None:
            unmatched_platforms.append(
                f"{os_name}-{arch} (expected {spec.asset_pattern} / {spec.fallback_patterns})"
            )
            continue

        matched_name = str(matched_raw["name"])
        assert spec.matches_asset(matched_name, tag=release.tag)

        parsed = asset_by_name[matched_name]
        assert parsed.download_url.startswith("https://")
        assert parsed.size > 0, f"Asset {matched_name} reported zero size"

        # If GitHub provides `digest`, verify parse_github_digest_sha256 extracts 64-hex sha256
        raw_digest = raw_by_name[matched_name].get("digest")
        if raw_digest is not None:
            extracted = parse_github_digest_sha256(raw_digest)
            assert extracted is not None and SHA256_HEX_RE.match(extracted), (
                f"Failed to parse GitHub digest {raw_digest!r} for {matched_name}"
            )
            assert parsed.sha256 == extracted

    assert not unmatched_platforms, (
        f"MAA release {release.tag} failed 6-platform asset matching:\n"
        + "\n".join(f"  - {item}" for item in unmatched_platforms)
        + f"\nAvailable assets: {sorted(asset_by_name.keys())}"
    )


@pytest.mark.live_github
@pytest.mark.asyncio
async def test_maa_beta_release_channel_resolution() -> None:
    """Verify `channel='beta'` resolves a non-draft release with a valid selected asset."""
    linux_x64 = resolve_platform_spec(os_name="Linux", arch="x86_64")
    async with GitHubClient() as client:
        release = await client.get_latest_release(
            MAA_CORE_REPO,
            channel="beta",
            platform_spec=linux_x64,
        )

    assert release.tag.startswith("v")
    assert release.draft is False
    assert release.selected_asset is not None, (
        f"No linux-x64 asset matched in beta release {release.tag}: "
        f"{[a.name for a in release.assets]}"
    )
    assert release.selected_asset.download_url.startswith("https://")
    assert release.selected_asset.size > 0


@pytest.mark.live_github
@pytest.mark.asyncio
async def test_maa_resource_latest_commit_and_schema_files() -> None:
    """Verify `MaaResource` latest commit metadata and Core release raw schema availability."""
    async with GitHubClient() as client:
        commit = await client.get_latest_commit(MAA_RESOURCE_REPO, branch="main")
        assert COMMIT_SHA_RE.match(commit.sha), f"Invalid commit SHA: {commit.sha!r}"
        assert commit.short_sha == commit.sha[:12]
        assert commit.tarball_url.startswith("https://codeload.github.com/")
        assert commit.sha in commit.tarball_url

        release = await client.get_latest_release(MAA_CORE_REPO, channel="stable")
        for rel_path in ("docs/maa-infra.schema.json", "docs/maa_tasks_schema.json"):
            raw = await client.get_raw_file(MAA_CORE_REPO, release.tag, rel_path)
            parsed = json.loads(raw.decode("utf-8"))
            assert isinstance(parsed, dict) and "$schema" in parsed
