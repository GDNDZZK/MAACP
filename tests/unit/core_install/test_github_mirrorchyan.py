# SPDX-License-Identifier: AGPL-3.0-only
"""Unit tests for `maacp.core.install.github` and `maacp.core.install.mirrorchyan`."""

from __future__ import annotations

import logging
from typing import Any

import httpx
import pytest
import respx

from maacp.core.install.github import (
    MAA_CORE_REPO,
    MAA_RESOURCE_REPO,
    GitHubClient,
    parse_github_digest_sha256,
)
from maacp.core.install.mirrorchyan import MirrorchyanClient
from maacp.core.install.platform import resolve_platform_spec
from maacp.errors import ErrorCode, MaacpError


def test_parse_github_digest_sha256() -> None:
    digest_hex = "a" * 64
    assert parse_github_digest_sha256(f"sha256:{digest_hex.upper()}") == digest_hex
    assert parse_github_digest_sha256(digest_hex) == digest_hex
    assert parse_github_digest_sha256("md5:123456") is None
    assert parse_github_digest_sha256("sha256:short") is None
    assert parse_github_digest_sha256(None) is None


@respx.mock
async def test_github_channels_token_and_digest() -> None:
    sha_hex = "1" * 64
    linux_spec = resolve_platform_spec(os_name="Linux", arch="x86_64")

    stable_route = respx.get(
        f"https://api.github.com/repos/{MAA_CORE_REPO}/releases/latest"
    ).mock(
        return_value=httpx.Response(
            200,
            json={
                "tag_name": "v6.23.5",
                "name": "v6.23.5",
                "prerelease": False,
                "draft": False,
                "assets": [
                    {
                        "name": "MAA-v6.23.5-linux-x86_64.tar.gz",
                        "browser_download_url": "https://dl.example/MAA-v6.23.5-linux-x86_64.tar.gz",
                        "size": 12345,
                        "digest": f"sha256:{sha_hex}",
                    }
                ],
            },
        )
    )

    releases_route = respx.get(
        f"https://api.github.com/repos/{MAA_CORE_REPO}/releases",
        params={"per_page": "15"},
    ).mock(
        return_value=httpx.Response(
            200,
            json=[
                {"tag_name": "v6.25.0-draft", "draft": True, "prerelease": True, "assets": []},
                {
                    "tag_name": "v6.24.0-alpha.1",
                    "draft": False,
                    "prerelease": True,
                    "assets": [
                        {
                            "name": "MAA-v6.24.0-alpha.1-linux-x86_64.tar.gz",
                            "browser_download_url": "https://dl.example/alpha.tar.gz",
                            "size": 999,
                        }
                    ],
                },
                {
                    "tag_name": "v6.24.0-beta.2",
                    "draft": False,
                    "prerelease": True,
                    "assets": [
                        {
                            "name": "MAA-v6.24.0-beta.2-linux-x86_64.tar.gz",
                            "browser_download_url": "https://dl.example/beta.tar.gz",
                            "size": 888,
                        }
                    ],
                },
            ],
        )
    )

    async with GitHubClient(
        token="ghp_test_secret_token",
        download_proxy="https://proxy.local",
    ) as gh:
        assert gh.has_token
        stable = await gh.get_latest_release(channel="stable", platform_spec=linux_spec)
        assert stable.tag == "v6.23.5"
        assert stable.selected_asset is not None
        assert stable.selected_asset.sha256 == sha_hex
        assert stable.selected_asset.download_url.startswith("https://proxy.local/https://dl.example/")
        auth_header = stable_route.calls[0].request.headers["Authorization"]
        assert auth_header == "Bearer ghp_test_secret_token"

        beta = await gh.get_latest_release(channel="beta", platform_spec=linux_spec)
        assert beta.tag == "v6.24.0-beta.2"

        alpha = await gh.get_latest_release(channel="alpha", platform_spec=linux_spec)
        assert alpha.tag == "v6.24.0-alpha.1"
        assert releases_route.call_count == 2


@respx.mock
async def test_github_rate_limit_and_commit() -> None:
    respx.get(f"https://api.github.com/repos/{MAA_CORE_REPO}/releases/latest").mock(
        return_value=httpx.Response(
            403,
            headers={"X-RateLimit-Remaining": "0"},
            json={"message": "API rate limit exceeded"},
        )
    )
    respx.get(f"https://api.github.com/repos/{MAA_RESOURCE_REPO}/commits/main").mock(
        return_value=httpx.Response(
            200,
            json={
                "sha": "abcdef1234567890abcdef1234567890abcdef12",
                "commit": {
                    "message": "Update stage data\n\nDetails",
                    "committer": {"date": "2026-12-19T08:00:00Z"},
                },
            },
        )
    )

    async with GitHubClient(token="") as gh:
        with pytest.raises(MaacpError) as exc_info:
            await gh.get_latest_release(channel="stable")
        assert exc_info.value.code == ErrorCode.UPSTREAM_ERROR
        assert exc_info.value.hint and "GITHUB_TOKEN" in exc_info.value.hint

        commit = await gh.get_latest_commit()
        assert commit.sha == "abcdef1234567890abcdef1234567890abcdef12"
        assert commit.short_sha == "abcdef123456"
        assert commit.message == "Update stage data"
        assert commit.tarball_url.endswith(f"/{commit.sha}")


@respx.mock
async def test_mirrorchyan_success_and_cdk_never_logged(caplog: pytest.LogCaptureFixture) -> None:
    secret_cdk = "SUPER_SECRET_CDK_99887766"
    spec = resolve_platform_spec(os_name="Windows", arch="x64")

    route = respx.get("https://mirrorchyan.com/api/resources/MAA/latest").mock(
        return_value=httpx.Response(
            200,
            json={
                "code": 0,
                "msg": "success",
                "data": {
                    "version_name": "v6.23.5",
                    "version_number": 62305,
                    "url": "https://cdn.mirrorchyan.com/MAA-v6.23.5-win-x64.zip",
                    "sha256": "b" * 64,
                    "filesize": 55555,
                    "update_type": "full",
                },
            },
        )
    )

    with caplog.at_level(logging.DEBUG, logger="maacp.installer.mirrorchyan"):
        async with MirrorchyanClient(cdk=secret_cdk) as mc:
            assert mc.has_cdk
            res = await mc.get_latest(
                "MAA",
                current_version="v6.23.0",
                channel="stable",
                platform_spec=spec,
            )

    assert res.version_name == "v6.23.5"
    assert res.url == "https://cdn.mirrorchyan.com/MAA-v6.23.5-win-x64.zip"
    assert res.sha256 == "b" * 64
    assert res.filesize == 55555

    sent_params = dict(route.calls[0].request.url.params)
    assert sent_params["cdk"] == secret_cdk
    assert sent_params["os"] == "win"
    assert sent_params["arch"] == "x64"
    assert sent_params["channel"] == "stable"
    assert sent_params["user_agent"] == "maacp"

    # CDK MUST NEVER appear anywhere in logs!
    for record in caplog.records:
        assert secret_cdk not in record.getMessage()


@respx.mock
@pytest.mark.parametrize(
    ("api_code", "expected_error_code"),
    [
        (1001, ErrorCode.UPSTREAM_BAD_REQUEST),
        (7001, ErrorCode.UPSTREAM_ERROR),
        (7002, ErrorCode.UPSTREAM_ERROR),
        (7003, ErrorCode.UPSTREAM_ERROR),
        (8001, ErrorCode.UPSTREAM_NOT_FOUND),
        (9999, ErrorCode.UPSTREAM_ERROR),
    ],
)
async def test_mirrorchyan_error_code_mapping_and_redaction(
    api_code: int,
    expected_error_code: ErrorCode,
) -> None:
    secret_cdk = "MY_PRIVATE_CDK_TOKEN_12345"
    respx.get("https://mirrorchyan.com/api/resources/MAA/latest").mock(
        return_value=httpx.Response(
            200,
            json={
                "code": api_code,
                "msg": f"upstream rejected cdk={secret_cdk}",
                "data": None,
            },
        )
    )
    async with MirrorchyanClient(cdk=secret_cdk) as mc:
        with pytest.raises(MaacpError) as exc_info:
            await mc.get_latest("MAA", include_platform=False)

    err = exc_info.value
    assert err.code == expected_error_code
    assert secret_cdk not in err.message
    assert secret_cdk not in str(err.details)
    assert err.details is not None
    assert err.details["upstream_code"] == api_code


@respx.mock
async def test_mirrorchyan_without_cdk_returns_version_without_url() -> None:
    def _check_no_cdk(request: httpx.Request) -> httpx.Response:
        assert "cdk" not in request.url.params
        return httpx.Response(
            200,
            json={
                "code": 0,
                "msg": "ok",
                "data": {"version_name": "v6.24.0", "file_sha256": "c" * 64},
            },
        )

    respx.get("https://mirrorchyan.com/api/resources/MAA/latest").mock(side_effect=_check_no_cdk)
    async with MirrorchyanClient(cdk="") as mc:
        assert not mc.has_cdk
        res: Any = await mc.get_latest("MAA", include_platform=False)
    assert res.version_name == "v6.24.0"
    assert res.url is None
    assert not res.has_download_url
    assert res.sha256 == "c" * 64
