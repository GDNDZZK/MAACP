# SPDX-License-Identifier: AGPL-3.0-only
"""Cross-platform asset mapping for MAA Core releases and Android platform-tools.

Maps all 6 supported platforms (Linux x64/arm64, Windows x64/arm64, macOS arm64/x64)
to official MAA GitHub Release asset patterns, MirrorChyan os/arch parameters,
shared library patterns, and Google Android platform-tools download URLs.
"""

from __future__ import annotations

import fnmatch
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any, Literal

from maacp.errors import ErrorCode, MaacpError
from maacp.util.platform import (
    ArchName,
    OsName,
    PlatformInfo,
    get_platform_info,
    normalize_arch,
    normalize_os,
)

ArchiveFormat = Literal["tar.gz", "zip"]
MirrorchyanOs = Literal["linux", "win", "macos"]
MirrorchyanArch = Literal["x64", "arm64"]

GOOGLE_PLATFORM_TOOLS_LINUX_X64 = (
    "https://dl.google.com/android/repository/platform-tools-latest-linux.zip"
)
GOOGLE_PLATFORM_TOOLS_WINDOWS = (
    "https://dl.google.com/android/repository/platform-tools-latest-windows.zip"
)
GOOGLE_PLATFORM_TOOLS_MACOS = (
    "https://dl.google.com/android/repository/platform-tools-latest-darwin.zip"
)


@dataclass(frozen=True, slots=True)
class PlatformAssetSpec:
    """Descriptor mapping an OS/arch pair to upstream release asset conventions."""

    os_name: OsName
    arch: ArchName
    asset_pattern: str
    asset_template: str
    fallback_patterns: tuple[str, ...]
    archive_format: ArchiveFormat
    mirrorchyan_os: MirrorchyanOs
    mirrorchyan_arch: MirrorchyanArch
    lib_patterns: tuple[str, ...]
    maacore_lib_name: str
    adb_exe_name: str
    adb_platform_tools_url: str | None

    @property
    def platform_key(self) -> str:
        """Canonical `<os>-<arch>` key."""
        return f"{self.os_name}-{self.arch}"

    def expected_asset_name(self, tag: str) -> str:
        """Return the canonical release asset filename for a given release `tag`."""
        return self.asset_template.format(tag=tag)

    def matches_asset(self, filename: str, *, tag: str | None = None) -> bool:
        """Return True if `filename` matches this platform's release asset rules."""
        if tag and filename == self.expected_asset_name(tag):
            return True
        if fnmatch.fnmatch(filename, self.asset_pattern):
            return True
        return any(fnmatch.fnmatch(filename, pat) for pat in self.fallback_patterns)

    def select_asset(
        self,
        assets: Sequence[Mapping[str, Any]],
        *,
        tag: str | None = None,
    ) -> Mapping[str, Any] | None:
        """Select the highest-priority matching asset dict from a GitHub Release."""
        if tag:
            exact = self.expected_asset_name(tag)
            for asset in assets:
                if str(asset.get("name", "")) == exact:
                    return asset

        for asset in assets:
            name = str(asset.get("name", ""))
            if fnmatch.fnmatch(name, self.asset_pattern):
                return asset

        for pat in self.fallback_patterns:
            for asset in assets:
                name = str(asset.get("name", ""))
                if fnmatch.fnmatch(name, pat):
                    return asset

        return None

    def is_shared_lib_filename(self, filename: str) -> bool:
        """Return True if `filename` is a shared library for this platform."""
        lower = filename.lower()
        return any(fnmatch.fnmatch(lower, pat.lower()) for pat in self.lib_patterns)


_PLATFORM_SPECS: dict[tuple[OsName, ArchName], PlatformAssetSpec] = {
    ("linux", "x64"): PlatformAssetSpec(
        os_name="linux",
        arch="x64",
        asset_pattern="MAA-v*-linux-x86_64.tar.gz",
        asset_template="MAA-{tag}-linux-x86_64.tar.gz",
        fallback_patterns=(
            "MAA-*-linux-x86_64.tar.gz",
            "MAA-*-linux-x64.tar.gz",
        ),
        archive_format="tar.gz",
        mirrorchyan_os="linux",
        mirrorchyan_arch="x64",
        lib_patterns=("*.so", "*.so.*"),
        maacore_lib_name="libMaaCore.so",
        adb_exe_name="adb",
        adb_platform_tools_url=GOOGLE_PLATFORM_TOOLS_LINUX_X64,
    ),
    ("linux", "arm64"): PlatformAssetSpec(
        os_name="linux",
        arch="arm64",
        asset_pattern="MAA-v*-linux-aarch64.tar.gz",
        asset_template="MAA-{tag}-linux-aarch64.tar.gz",
        fallback_patterns=(
            "MAA-*-linux-aarch64.tar.gz",
            "MAA-*-linux-arm64.tar.gz",
        ),
        archive_format="tar.gz",
        mirrorchyan_os="linux",
        mirrorchyan_arch="arm64",
        lib_patterns=("*.so", "*.so.*"),
        maacore_lib_name="libMaaCore.so",
        adb_exe_name="adb",
        adb_platform_tools_url=None,
    ),
    ("windows", "x64"): PlatformAssetSpec(
        os_name="windows",
        arch="x64",
        asset_pattern="MAA-v*-win-x64.zip",
        asset_template="MAA-{tag}-win-x64.zip",
        fallback_patterns=(
            "MAA-*-win-x64.zip",
            "MAA-*-win-x86_64.zip",
        ),
        archive_format="zip",
        mirrorchyan_os="win",
        mirrorchyan_arch="x64",
        lib_patterns=("*.dll",),
        maacore_lib_name="MaaCore.dll",
        adb_exe_name="adb.exe",
        adb_platform_tools_url=GOOGLE_PLATFORM_TOOLS_WINDOWS,
    ),
    ("windows", "arm64"): PlatformAssetSpec(
        os_name="windows",
        arch="arm64",
        asset_pattern="MAA-v*-win-arm64.zip",
        asset_template="MAA-{tag}-win-arm64.zip",
        fallback_patterns=(
            "MAA-*-win-arm64.zip",
            "MAA-*-win-aarch64.zip",
        ),
        archive_format="zip",
        mirrorchyan_os="win",
        mirrorchyan_arch="arm64",
        lib_patterns=("*.dll",),
        maacore_lib_name="MaaCore.dll",
        adb_exe_name="adb.exe",
        adb_platform_tools_url=GOOGLE_PLATFORM_TOOLS_WINDOWS,
    ),
    ("macos", "arm64"): PlatformAssetSpec(
        os_name="macos",
        arch="arm64",
        asset_pattern="MAA-v*-macos-runtime-universal.zip",
        asset_template="MAA-{tag}-macos-runtime-universal.zip",
        fallback_patterns=(
            "MAA-*-macos-runtime-universal.zip",
            "MAA-*-macos-universal.zip",
            "MAA-*-macos-arm64.zip",
        ),
        archive_format="zip",
        mirrorchyan_os="macos",
        mirrorchyan_arch="arm64",
        lib_patterns=("*.dylib",),
        maacore_lib_name="libMaaCore.dylib",
        adb_exe_name="adb",
        adb_platform_tools_url=GOOGLE_PLATFORM_TOOLS_MACOS,
    ),
    ("macos", "x64"): PlatformAssetSpec(
        os_name="macos",
        arch="x64",
        asset_pattern="MAA-v*-macos-runtime-universal.zip",
        asset_template="MAA-{tag}-macos-runtime-universal.zip",
        fallback_patterns=(
            "MAA-*-macos-runtime-universal.zip",
            "MAA-*-macos-universal.zip",
            "MAA-*-macos-x64.zip",
            "MAA-*-macos-x86_64.zip",
        ),
        archive_format="zip",
        mirrorchyan_os="macos",
        mirrorchyan_arch="x64",
        lib_patterns=("*.dylib",),
        maacore_lib_name="libMaaCore.dylib",
        adb_exe_name="adb",
        adb_platform_tools_url=GOOGLE_PLATFORM_TOOLS_MACOS,
    ),
}


def all_platform_specs() -> dict[tuple[OsName, ArchName], PlatformAssetSpec]:
    """Return a shallow copy of all 6 supported platform asset specifications."""
    return dict(_PLATFORM_SPECS)


def resolve_platform_spec(
    platform_info: PlatformInfo | None = None,
    *,
    os_name: str | None = None,
    arch: str | None = None,
) -> PlatformAssetSpec:
    """Resolve the `PlatformAssetSpec` for the host or explicitly specified OS/arch."""
    try:
        if os_name is not None or arch is not None:
            host = platform_info or get_platform_info()
            resolved_os = normalize_os(os_name) if os_name is not None else host.os_name
            resolved_arch = normalize_arch(arch) if arch is not None else host.arch
        else:
            info = platform_info or get_platform_info()
            resolved_os = info.os_name
            resolved_arch = info.arch
    except ValueError as exc:
        raise MaacpError(
            ErrorCode.INTERNAL,
            f"Unsupported host platform for MAA Core installation: {exc}",
            details={"os": os_name, "arch": arch},
        ) from exc

    key = (resolved_os, resolved_arch)
    spec = _PLATFORM_SPECS.get(key)
    if spec is None:
        raise MaacpError(
            ErrorCode.INTERNAL,
            f"No MAA Core asset mapping for platform {resolved_os}/{resolved_arch}",
            details={"os": resolved_os, "arch": resolved_arch},
        )
    return spec


def apply_download_proxy(url: str, download_proxy: str = "") -> str:
    """Prepend `download_proxy` prefix to `url` when configured (ARCHITECTURE §6.2)."""
    proxy = download_proxy.strip()
    if not proxy:
        return url
    if url.startswith(proxy):
        return url
    normalized_proxy = proxy if proxy.endswith("/") else f"{proxy}/"
    return f"{normalized_proxy}{url}"


__all__ = [
    "GOOGLE_PLATFORM_TOOLS_LINUX_X64",
    "GOOGLE_PLATFORM_TOOLS_MACOS",
    "GOOGLE_PLATFORM_TOOLS_WINDOWS",
    "ArchiveFormat",
    "MirrorchyanArch",
    "MirrorchyanOs",
    "PlatformAssetSpec",
    "all_platform_specs",
    "apply_download_proxy",
    "resolve_platform_spec",
]
