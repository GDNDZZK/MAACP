# SPDX-License-Identifier: AGPL-3.0-only
"""Live contract tests against the MirrorChyan (Mirror酱) update API.

Skipped by default (see `pyproject.toml` addopts) and gracefully skipped whenever
`MAACP_TEST_MIRRORCHYAN_CDK` is unset or empty. Run explicitly with:
    MAACP_TEST_MIRRORCHYAN_CDK=... pytest tests/contract/test_mirrorchyan_live.py \
        -m live_mirrorchyan -v

Security invariant: the configured CDK is NEVER printed, logged, or embedded in
assertion failure messages.
"""

from __future__ import annotations

import importlib
import os
import re

import httpx
import pytest

# Preload daemon.services before core.install to avoid W5/W8 eager-import cycle.
importlib.import_module("maacp.daemon.services")
from maacp.core.install.mirrorchyan import (  # noqa: E402
    DEFAULT_MIRRORCHYAN_API_BASE,
    MIRRORCHYAN_MAA_CORE_ID,
    MIRRORCHYAN_MAA_RESOURCE_ID,
    MirrorchyanClient,
)
from maacp.core.install.platform import resolve_platform_spec  # noqa: E402

SHA256_HEX_RE = re.compile(r"^[0-9a-f]{64}$")


def _require_mirrorchyan_cdk() -> str:
    """Return `MAACP_TEST_MIRRORCHYAN_CDK` or skip gracefully when unset."""
    cdk = os.environ.get("MAACP_TEST_MIRRORCHYAN_CDK", "").strip()
    if not cdk:
        pytest.skip(
            "MAACP_TEST_MIRRORCHYAN_CDK is not set; skipping live MirrorChyan contract tests"
        )
    return cdk


@pytest.mark.live_mirrorchyan
@pytest.mark.asyncio
async def test_mirrorchyan_maa_core_latest_for_primary_platforms() -> None:
    """Verify MirrorChyan `/resources/MAA/latest` contract fields (V3) across OS targets."""
    cdk = _require_mirrorchyan_cdk()

    # Probe one spec per OS family to verify os/arch mapping without wasting CDK quota
    targets = (
        resolve_platform_spec(os_name="Linux", arch="x86_64"),
        resolve_platform_spec(os_name="Windows", arch="AMD64"),
        resolve_platform_spec(os_name="Darwin", arch="arm64"),
    )

    async with MirrorchyanClient(cdk=cdk) as client:
        assert client.has_cdk is True
        for spec in targets:
            release = await client.get_latest(
                MIRRORCHYAN_MAA_CORE_ID,
                channel="stable",
                platform_spec=spec,
                include_platform=True,
            )
            assert release.resource_id == MIRRORCHYAN_MAA_CORE_ID
            assert release.version_name, f"Empty version_name for {spec.platform_key}"
            assert release.has_download_url and release.url is not None
            assert release.url.startswith("https://"), (
                f"Expected HTTPS download URL for {spec.platform_key}"
            )
            if release.sha256 is not None:
                assert SHA256_HEX_RE.match(release.sha256), (
                    f"Invalid sha256 format for {spec.platform_key}"
                )
            if release.filesize is not None:
                assert release.filesize > 0


@pytest.mark.live_mirrorchyan
@pytest.mark.asyncio
async def test_mirrorchyan_maa_resource_latest() -> None:
    """Verify MirrorChyan `/resources/MaaResource/latest` returns valid version & URL."""
    cdk = _require_mirrorchyan_cdk()

    async with MirrorchyanClient(cdk=cdk) as client:
        release = await client.get_latest(
            MIRRORCHYAN_MAA_RESOURCE_ID,
            channel="stable",
            include_platform=False,
        )

    assert release.resource_id == MIRRORCHYAN_MAA_RESOURCE_ID
    assert release.version_name
    assert release.has_download_url and release.url is not None
    assert release.url.startswith("https://")


@pytest.mark.live_mirrorchyan
@pytest.mark.asyncio
async def test_mirrorchyan_v3_raw_response_schema_and_redaction() -> None:
    """Lock IMPLEMENTATION_PLAN.md §6 V3 raw keys (`data.url`, `version_name`, `sha256`)."""
    cdk = _require_mirrorchyan_cdk()
    spec = resolve_platform_spec(os_name="Linux", arch="x86_64")

    async with httpx.AsyncClient(timeout=httpx.Timeout(30.0), follow_redirects=True) as http:
        resp = await http.get(
            f"{DEFAULT_MIRRORCHYAN_API_BASE}/resources/{MIRRORCHYAN_MAA_CORE_ID}/latest",
            params={
                "current_version": "",
                "channel": "stable",
                "os": spec.mirrorchyan_os,
                "arch": spec.mirrorchyan_arch,
                "user_agent": "maacp",
                "cdk": cdk,
            },
            headers={"Accept": "application/json"},
        )

    assert resp.status_code == 200, f"Unexpected HTTP status {resp.status_code} from MirrorChyan"
    payload = resp.json()
    assert isinstance(payload, dict)
    assert payload.get("code") == 0, f"MirrorChyan returned non-zero code: {payload.get('code')}"

    data = payload.get("data")
    assert isinstance(data, dict)
    assert isinstance(data.get("version_name"), str) and data["version_name"].strip()
    assert isinstance(data.get("url"), str) and data["url"].startswith("https://")
    sha = data.get("sha256") or data.get("file_sha256")
    if sha is not None:
        assert isinstance(sha, str) and SHA256_HEX_RE.match(sha.strip().lower())

    # Ensure the raw response body does not echo the CDK back
    assert cdk not in resp.text
