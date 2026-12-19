# SPDX-License-Identifier: AGPL-3.0-only
"""Cross-platform OS/architecture normalization and UTC timestamp helpers."""

from __future__ import annotations

import os
import platform
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Literal

OsName = Literal["linux", "windows", "macos"]
ArchName = Literal["x64", "arm64"]


def normalize_os(system: str | None = None) -> OsName:
    """Normalize `platform.system()` into `linux`, `windows`, or `macos`."""
    raw = (platform.system() if system is None else system).strip().lower()
    if raw.startswith("linux"):
        return "linux"
    if raw.startswith("win") or raw in {"cygwin", "msys"}:
        return "windows"
    if raw in {"darwin", "macos", "osx"}:
        return "macos"
    raise ValueError(f"Unsupported operating system: {system or platform.system()}")


def normalize_arch(machine: str | None = None) -> ArchName:
    """Normalize `platform.machine()` into `x64` or `arm64`."""
    raw = (platform.machine() if machine is None else machine).strip().lower()
    if raw in {"x86_64", "amd64", "x64"}:
        return "x64"
    if raw in {"aarch64", "arm64"}:
        return "arm64"
    raise ValueError(f"Unsupported CPU architecture: {machine or platform.machine()}")


@dataclass(frozen=True, slots=True)
class PlatformInfo:
    """Normalized host platform descriptor used by installer, loader, and worker."""

    os_name: OsName
    arch: ArchName

    @property
    def is_linux(self) -> bool:
        return self.os_name == "linux"

    @property
    def is_windows(self) -> bool:
        return self.os_name == "windows"

    @property
    def is_macos(self) -> bool:
        return self.os_name == "macos"

    @property
    def is_posix(self) -> bool:
        return os.name == "posix"

    @property
    def shared_lib_ext(self) -> str:
        if self.os_name == "windows":
            return ".dll"
        if self.os_name == "macos":
            return ".dylib"
        return ".so"

    @property
    def maacore_lib_name(self) -> str:
        if self.os_name == "windows":
            return "MaaCore.dll"
        if self.os_name == "macos":
            return "libMaaCore.dylib"
        return "libMaaCore.so"

    @property
    def adb_exe_name(self) -> str:
        return "adb.exe" if self.os_name == "windows" else "adb"


def get_platform_info() -> PlatformInfo:
    """Inspect the current host OS and architecture."""
    return PlatformInfo(os_name=normalize_os(), arch=normalize_arch())


def utc_now() -> datetime:
    """Return the current timezone-aware UTC datetime."""
    return datetime.now(tz=UTC)


def utc_now_iso(*, timespec: str = "seconds") -> str:
    """Return current UTC timestamp formatted as ISO-8601 ending with `Z`."""
    return format_iso_utc(utc_now(), timespec=timespec)


def format_iso_utc(dt: datetime, *, timespec: str = "seconds") -> str:
    """Format a datetime as an ISO-8601 UTC string ending with `Z`."""
    aware = dt.replace(tzinfo=UTC) if dt.tzinfo is None else dt.astimezone(UTC)
    text = aware.isoformat(timespec=timespec)
    return text[:-6] + "Z" if text.endswith("+00:00") else text


def parse_iso_utc(value: str) -> datetime:
    """Parse an ISO-8601 string (with `Z` or offset) into a UTC datetime."""
    normalized = value[:-1] + "+00:00" if value.endswith("Z") else value
    dt = datetime.fromisoformat(normalized)
    return dt.replace(tzinfo=UTC) if dt.tzinfo is None else dt.astimezone(UTC)


__all__ = [
    "ArchName",
    "OsName",
    "PlatformInfo",
    "format_iso_utc",
    "get_platform_info",
    "normalize_arch",
    "normalize_os",
    "parse_iso_utc",
    "utc_now",
    "utc_now_iso",
]
