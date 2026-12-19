# SPDX-License-Identifier: AGPL-3.0-only
"""Unit tests for `maacp.core.install.platform`."""

from __future__ import annotations

import pytest

from maacp.core.install.platform import (
    all_platform_specs,
    apply_download_proxy,
    resolve_platform_spec,
)
from maacp.errors import ErrorCode, MaacpError


@pytest.mark.parametrize(
    ("os_name", "arch", "expected_asset", "mc_os", "mc_arch", "lib_name", "has_adb_url"),
    [
        (
            "Linux",
            "x86_64",
            "MAA-v6.23.5-linux-x86_64.tar.gz",
            "linux",
            "x64",
            "libMaaCore.so",
            True,
        ),
        (
            "Linux",
            "aarch64",
            "MAA-v6.23.5-linux-aarch64.tar.gz",
            "linux",
            "arm64",
            "libMaaCore.so",
            False,
        ),
        (
            "Windows",
            "AMD64",
            "MAA-v6.23.5-win-x64.zip",
            "win",
            "x64",
            "MaaCore.dll",
            True,
        ),
        (
            "Windows",
            "ARM64",
            "MAA-v6.23.5-win-arm64.zip",
            "win",
            "arm64",
            "MaaCore.dll",
            True,
        ),
        (
            "Darwin",
            "arm64",
            "MAA-v6.23.5-macos-runtime-universal.zip",
            "macos",
            "arm64",
            "libMaaCore.dylib",
            True,
        ),
        (
            "Darwin",
            "x86_64",
            "MAA-v6.23.5-macos-runtime-universal.zip",
            "macos",
            "x64",
            "libMaaCore.dylib",
            True,
        ),
    ],
)
def test_six_platform_mappings(
    os_name: str,
    arch: str,
    expected_asset: str,
    mc_os: str,
    mc_arch: str,
    lib_name: str,
    has_adb_url: bool,
) -> None:
    spec = resolve_platform_spec(os_name=os_name, arch=arch)
    assert spec.expected_asset_name("v6.23.5") == expected_asset
    assert spec.matches_asset(expected_asset, tag="v6.23.5")
    assert spec.mirrorchyan_os == mc_os
    assert spec.mirrorchyan_arch == mc_arch
    assert spec.maacore_lib_name == lib_name
    assert (spec.adb_platform_tools_url is not None) is has_adb_url


def test_all_platform_specs_contains_exactly_six() -> None:
    specs = all_platform_specs()
    assert len(specs) == 6
    assert set(specs.keys()) == {
        ("linux", "x64"),
        ("linux", "arm64"),
        ("windows", "x64"),
        ("windows", "arm64"),
        ("macos", "arm64"),
        ("macos", "x64"),
    }


def test_select_asset_priority_and_fallbacks() -> None:
    spec = resolve_platform_spec(os_name="Darwin", arch="arm64")
    assets = [
        {"name": "MAA-v6.23.5-linux-x86_64.tar.gz", "browser_download_url": "https://x/linux"},
        {"name": "MAA-v6.23.5-macos-universal.zip", "browser_download_url": "https://x/old"},
        {
            "name": "MAA-v6.23.5-macos-runtime-universal.zip",
            "browser_download_url": "https://x/new",
        },
    ]
    selected = spec.select_asset(assets, tag="v6.23.5")
    assert selected is not None
    assert selected["browser_download_url"] == "https://x/new"

    # Fallback when runtime-universal is absent
    fallback_selected = spec.select_asset(assets[:2], tag="v6.23.5")
    assert fallback_selected is not None
    assert fallback_selected["browser_download_url"] == "https://x/old"

    # Unmatched returns None
    assert spec.select_asset(assets[:1], tag="v6.23.5") is None


def test_shared_lib_filename_matching() -> None:
    linux = resolve_platform_spec(os_name="Linux", arch="x86_64")
    assert linux.is_shared_lib_filename("libMaaCore.so")
    assert linux.is_shared_lib_filename("libonnxruntime.so.1.18.1")
    assert not linux.is_shared_lib_filename("MAA.exe")
    assert not linux.is_shared_lib_filename("MaaCore.dll")

    win = resolve_platform_spec(os_name="Windows", arch="x64")
    assert win.is_shared_lib_filename("MaaCore.dll")
    assert win.is_shared_lib_filename("ONNXRUNTIME.DLL")
    assert not win.is_shared_lib_filename("MAA.exe")


def test_unsupported_platform_raises_maacp_error() -> None:
    with pytest.raises(MaacpError) as exc_info:
        resolve_platform_spec(os_name="FreeBSD", arch="x86_64")
    assert exc_info.value.code == ErrorCode.INTERNAL


def test_apply_download_proxy() -> None:
    url = "https://github.com/MaaAssistantArknights/a.tar.gz"
    assert apply_download_proxy(url, "") == url
    assert (
        apply_download_proxy(url, "https://mirror.example.com")
        == f"https://mirror.example.com/{url}"
    )
    assert (
        apply_download_proxy(url, "https://mirror.example.com/")
        == f"https://mirror.example.com/{url}"
    )
    proxied = f"https://mirror.example.com/{url}"
    assert apply_download_proxy(proxied, "https://mirror.example.com/") == proxied
