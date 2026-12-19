# SPDX-License-Identifier: AGPL-3.0-only
"""Built-in cross-platform installer & updater for MAA Core, MaaResource, and activity data."""

from __future__ import annotations

from maacp.core.install.activity import (
    DEFAULT_ACTIVITY_TASKS_URL,
    DEFAULT_STAGE_ACTIVITY_URL,
    ActivityFileResult,
    ActivityUpdateResult,
    get_activity_status,
    update_activity_data,
)
from maacp.core.install.adb_tools import (
    LINUX_ARM64_ADB_HINT,
    AdbInstallResult,
    get_installed_adb_tools_path,
    install_adb_platform_tools,
)
from maacp.core.install.core_pkg import (
    CoreInstallResult,
    CoreUpdateCheck,
    check_core_update,
    fetch_core_schemas,
    install_core_package,
    run_core_selftest,
)
from maacp.core.install.download import (
    CHECKSUM_MISMATCH,
    ChecksumMismatchError,
    DownloadResult,
    compute_file_sha256,
    download_file,
)
from maacp.core.install.extract import (
    ArchiveSecurityError,
    CoreExtractResult,
    clear_macos_quarantine,
    codesign_macos_libs,
    extract_archive,
    extract_core_archive,
)
from maacp.core.install.github import (
    MAA_CORE_REPO,
    MAA_RESOURCE_REPO,
    CommitInfo,
    GitHubClient,
    ReleaseAsset,
    ReleaseChannel,
    ReleaseInfo,
    parse_github_digest_sha256,
)
from maacp.core.install.manager import (
    InstallManager,
    UpdateComponent,
    UpdatePhase,
    UpdateProgress,
)
from maacp.core.install.mirrorchyan import (
    MIRRORCHYAN_MAA_CORE_ID,
    MIRRORCHYAN_MAA_RESOURCE_ID,
    MirrorchyanClient,
    MirrorchyanRelease,
)
from maacp.core.install.platform import (
    PlatformAssetSpec,
    all_platform_specs,
    apply_download_proxy,
    resolve_platform_spec,
)
from maacp.core.install.resource import (
    ResourceCheckResult,
    ResourceInstallResult,
    check_resource_update,
    install_resource_overlay,
)

__all__ = [
    "CHECKSUM_MISMATCH",
    "DEFAULT_ACTIVITY_TASKS_URL",
    "DEFAULT_STAGE_ACTIVITY_URL",
    "LINUX_ARM64_ADB_HINT",
    "MAA_CORE_REPO",
    "MAA_RESOURCE_REPO",
    "MIRRORCHYAN_MAA_CORE_ID",
    "MIRRORCHYAN_MAA_RESOURCE_ID",
    "ActivityFileResult",
    "ActivityUpdateResult",
    "AdbInstallResult",
    "ArchiveSecurityError",
    "ChecksumMismatchError",
    "CommitInfo",
    "CoreExtractResult",
    "CoreInstallResult",
    "CoreUpdateCheck",
    "DownloadResult",
    "GitHubClient",
    "InstallManager",
    "MirrorchyanClient",
    "MirrorchyanRelease",
    "PlatformAssetSpec",
    "ReleaseAsset",
    "ReleaseChannel",
    "ReleaseInfo",
    "ResourceCheckResult",
    "ResourceInstallResult",
    "UpdateComponent",
    "UpdatePhase",
    "UpdateProgress",
    "all_platform_specs",
    "apply_download_proxy",
    "check_core_update",
    "check_resource_update",
    "clear_macos_quarantine",
    "codesign_macos_libs",
    "compute_file_sha256",
    "download_file",
    "extract_archive",
    "extract_core_archive",
    "fetch_core_schemas",
    "get_activity_status",
    "get_installed_adb_tools_path",
    "install_adb_platform_tools",
    "install_core_package",
    "install_resource_overlay",
    "parse_github_digest_sha256",
    "resolve_platform_spec",
    "run_core_selftest",
    "update_activity_data",
]
