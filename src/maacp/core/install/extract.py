# SPDX-License-Identifier: AGPL-3.0-only
"""Safe selective archive extractor with zip-slip/symlink protection and macOS post-processing.

Supports `.zip`, `.tar.gz`/`.tgz`, `.tar.xz`/`.txz`, and `.tar` archives.
Strictly prevents path traversal (absolute paths, Windows drive letters, `..` components)
and symlink/hardlink escapes outside the destination directory.
"""

from __future__ import annotations

import logging
import os
import posixpath
import shutil
import stat
import subprocess
import sys
import tarfile
import zipfile
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path, PurePosixPath, PureWindowsPath

from maacp.core.install.platform import PlatformAssetSpec, resolve_platform_spec
from maacp.errors import ErrorCode, MaacpError
from maacp.util.proc import subprocess_no_window_kwargs

logger = logging.getLogger("maacp.installer.extract")

CommandRunner = Callable[[list[str]], subprocess.CompletedProcess[str]]
PathMapper = Callable[[str], str | None]


class ArchiveSecurityError(MaacpError):
    """Raised when an archive member attempts path traversal or symlink escape."""

    def __init__(self, reason: str, member: str, message: str) -> None:
        super().__init__(
            ErrorCode.VALIDATION_REJECTED,
            message,
            details={"reason": reason, "member": member},
        )


@dataclass(frozen=True, slots=True)
class CoreExtractResult:
    """Summary of extracted MAA Core package files."""

    target_dir: Path
    lib_dir: Path
    resource_dir: Path
    extracted_libs: tuple[Path, ...]
    extracted_resource_files: int
    quarantine_cleared: bool = False
    codesigned_libs: tuple[Path, ...] = ()


def _default_runner(cmd: list[str]) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        cmd,
        check=False,
        capture_output=True,
        text=True,
        timeout=60,
        **subprocess_no_window_kwargs(),
    )


def _validate_and_normalize_member_path(raw_name: str, *, strip_components: int = 0) -> str:
    """Validate an archive member path and return its safe normalized POSIX relative path.

    Raises `ArchiveSecurityError` on absolute paths, Windows drive prefixes,
    null bytes, or `..` traversal components.
    """
    if "\x00" in raw_name:
        raise ArchiveSecurityError(
            "PATH_TRAVERSAL",
            raw_name,
            f"Archive member contains NUL byte: {raw_name!r}",
        )

    # Check raw name before slash normalization for leading slashes or Windows drives.
    if raw_name.startswith(("/", "\\")):
        raise ArchiveSecurityError(
            "PATH_TRAVERSAL",
            raw_name,
            f"Archive member has absolute path: {raw_name!r}",
        )

    win_path = PureWindowsPath(raw_name)
    if win_path.is_absolute() or win_path.drive:
        raise ArchiveSecurityError(
            "PATH_TRAVERSAL",
            raw_name,
            f"Archive member has absolute or drive-qualified path: {raw_name!r}",
        )

    normalized = raw_name.replace("\\", "/")
    raw_parts = [p for p in normalized.split("/") if p not in ("", ".")]

    for part in raw_parts:
        if part == "..":
            raise ArchiveSecurityError(
                "PATH_TRAVERSAL",
                raw_name,
                f"Archive member attempts parent directory traversal: {raw_name!r}",
            )
        if ":" in part and len(part) >= 2 and part[1] == ":":
            raise ArchiveSecurityError(
                "PATH_TRAVERSAL",
                raw_name,
                f"Archive member contains drive prefix: {raw_name!r}",
            )

    if strip_components > 0:
        if len(raw_parts) <= strip_components:
            return ""
        raw_parts = raw_parts[strip_components:]

    if not raw_parts:
        return ""
    return "/".join(raw_parts)


def _resolve_safe_destination(dest_root: Path, rel_posix: str, *, member: str) -> Path:
    """Resolve `rel_posix` inside `dest_root`, ensuring no symlink or path escape occurs."""
    if not rel_posix or rel_posix.startswith("/"):
        raise ArchiveSecurityError(
            "PATH_TRAVERSAL",
            member,
            f"Invalid mapped relative path {rel_posix!r} for member {member!r}",
        )
    parts = [p for p in rel_posix.replace("\\", "/").split("/") if p not in ("", ".")]
    if not parts or any(p == ".." for p in parts):
        raise ArchiveSecurityError(
            "PATH_TRAVERSAL",
            member,
            f"Mapped path attempts traversal: {rel_posix!r}",
        )

    # Guard against pre-existing symlinks in parent chain escaping dest_root.
    current = dest_root
    for part in parts[:-1]:
        current = current / part
        if current.is_symlink():
            resolved_dir = current.resolve()
            if not resolved_dir.is_relative_to(dest_root):
                raise ArchiveSecurityError(
                    "SYMLINK_ESCAPE",
                    member,
                    f"Parent directory symlink escapes extraction root: {current}",
                )

    target = dest_root.joinpath(*parts)
    # Check resolved parent + final component (without following final target if symlink).
    resolved_parent = target.parent.resolve()
    if not resolved_parent.is_relative_to(dest_root):
        raise ArchiveSecurityError(
            "PATH_TRAVERSAL",
            member,
            f"Resolved parent escapes extraction root for member {member!r}",
        )
    return target


def _validate_symlink_target(
    dest_root: Path,
    target_path: Path,
    linkname: str,
    *,
    member: str,
    is_hardlink: bool = False,
) -> None:
    """Ensure a symlink or hardlink target cannot escape `dest_root`."""
    if not linkname or "\x00" in linkname:
        raise ArchiveSecurityError(
            "SYMLINK_ESCAPE",
            member,
            f"Invalid empty/NUL link target in archive member {member!r}",
        )
    if linkname.startswith(("/", "\\")):
        raise ArchiveSecurityError(
            "SYMLINK_ESCAPE",
            member,
            f"Absolute symlink/hardlink target forbidden: {member!r} -> {linkname!r}",
        )
    win_link = PureWindowsPath(linkname)
    if win_link.is_absolute() or win_link.drive:
        raise ArchiveSecurityError(
            "SYMLINK_ESCAPE",
            member,
            f"Drive-qualified symlink/hardlink target forbidden: {member!r} -> {linkname!r}",
        )

    link_posix = linkname.replace("\\", "/")
    if is_hardlink:
        resolved_link = (dest_root / PurePosixPath(link_posix)).resolve()
    else:
        # Compute logical target relative to target_path.parent
        rel_parent = target_path.parent.relative_to(dest_root).as_posix()
        joined = posixpath.normpath(
            posixpath.join(rel_parent, link_posix) if rel_parent != "." else link_posix
        )
        if joined == ".." or joined.startswith("../") or joined.startswith("/"):
            raise ArchiveSecurityError(
                "SYMLINK_ESCAPE",
                member,
                f"Symlink escapes extraction root: {member!r} -> {linkname!r}",
            )
        resolved_link = (dest_root / joined).resolve()

    if not resolved_link.is_relative_to(dest_root):
        raise ArchiveSecurityError(
            "SYMLINK_ESCAPE",
            member,
            f"Resolved link target escapes extraction root: {member!r} -> {linkname!r}",
        )


def _is_zip_symlink(info: zipfile.ZipInfo) -> bool:
    unix_mode = info.external_attr >> 16
    return stat.S_ISLNK(unix_mode)


def _zip_unix_mode(info: zipfile.ZipInfo) -> int | None:
    unix_mode = info.external_attr >> 16
    perms = stat.S_IMODE(unix_mode)
    return perms if perms else None


def _is_tar_archive(path: Path) -> bool:
    lower = path.name.lower()
    return lower.endswith((".tar.gz", ".tgz", ".tar.xz", ".txz", ".tar.bz2", ".tar"))


def extract_archive(
    archive_path: Path,
    dest_dir: Path,
    *,
    strip_components: int = 0,
    map_path_fn: PathMapper | None = None,
    allow_safe_symlinks: bool = False,
) -> list[Path]:
    """Safely extract a `.zip` or `.tar.*` archive into `dest_dir`.

    Args:
        archive_path: Path to `.zip`, `.tar.gz`/`.tgz`, `.tar.xz`/`.txz`, or `.tar`.
        dest_dir: Extraction root directory (created if missing).
        strip_components: Number of leading path components to strip from members.
        map_path_fn: Optional callback mapping normalized member relative POSIX path
            to a target relative path under `dest_dir` (or returning `None` to skip).
        allow_safe_symlinks: If False (default), reject all symlinks/hardlinks.
            If True, allow relative symlinks strictly contained inside `dest_dir`.

    Returns:
        List of extracted file/symlink paths.
    """
    src = Path(archive_path)
    dest_root = Path(dest_dir).resolve()
    dest_root.mkdir(parents=True, exist_ok=True)

    if src.name.lower().endswith(".zip") or (
        not _is_tar_archive(src) and zipfile.is_zipfile(src)
    ):
        return _extract_zip(
            src,
            dest_root,
            strip_components=strip_components,
            map_path_fn=map_path_fn,
            allow_safe_symlinks=allow_safe_symlinks,
        )

    if _is_tar_archive(src) or tarfile.is_tarfile(src):
        return _extract_tar(
            src,
            dest_root,
            strip_components=strip_components,
            map_path_fn=map_path_fn,
            allow_safe_symlinks=allow_safe_symlinks,
        )

    raise MaacpError(
        ErrorCode.VALIDATION_REJECTED,
        f"Unsupported or corrupted archive format: {src.name}",
        details={"path": str(src)},
    )


def _extract_zip(
    src: Path,
    dest_root: Path,
    *,
    strip_components: int,
    map_path_fn: PathMapper | None,
    allow_safe_symlinks: bool,
) -> list[Path]:
    extracted: list[Path] = []
    try:
        with zipfile.ZipFile(src, "r") as zf:
            for info in zf.infolist():
                # Validate EVERY entry even if skipped, to catch malicious archives early.
                rel_posix = _validate_and_normalize_member_path(
                    info.filename,
                    strip_components=strip_components,
                )
                is_symlink = _is_zip_symlink(info)
                if is_symlink and not allow_safe_symlinks:
                    raise ArchiveSecurityError(
                        "SYMLINK_ESCAPE",
                        info.filename,
                        f"Symlink entry forbidden in zip archive: {info.filename!r}",
                    )
                if not rel_posix or info.is_dir():
                    continue

                mapped = map_path_fn(rel_posix) if map_path_fn is not None else rel_posix
                if mapped is None:
                    continue

                target = _resolve_safe_destination(dest_root, mapped, member=info.filename)
                target.parent.mkdir(parents=True, exist_ok=True)

                if is_symlink:
                    link_target = zf.read(info).decode("utf-8", errors="strict").strip()
                    _validate_symlink_target(
                        dest_root,
                        target,
                        link_target,
                        member=info.filename,
                    )
                    if target.exists() or target.is_symlink():
                        target.unlink()
                    os.symlink(link_target, target)
                    extracted.append(target)
                    continue

                if target.is_symlink():
                    target.unlink()
                with zf.open(info, "r") as src_fh, target.open("wb") as dst_fh:
                    shutil.copyfileobj(src_fh, dst_fh, length=65_536)

                if os.name == "posix":
                    perms = _zip_unix_mode(info)
                    if perms is not None:
                        os.chmod(target, perms & 0o755)
                extracted.append(target)
    except zipfile.BadZipFile as exc:
        raise MaacpError(
            ErrorCode.UPSTREAM_ERROR,
            f"Corrupted zip archive {src.name}: {exc}",
            details={"path": str(src)},
        ) from exc
    return extracted


def _extract_tar(
    src: Path,
    dest_root: Path,
    *,
    strip_components: int,
    map_path_fn: PathMapper | None,
    allow_safe_symlinks: bool,
) -> list[Path]:
    extracted: list[Path] = []
    try:
        with tarfile.open(src, "r:*") as tf:
            for member in tf.getmembers():
                # Validate EVERY member path before filtering to catch zip-slip attempts.
                rel_posix = _validate_and_normalize_member_path(
                    member.name,
                    strip_components=strip_components,
                )

                if member.isdev() or member.ischr() or member.isblk() or member.isfifo():
                    raise ArchiveSecurityError(
                        "SPECIAL_FILE",
                        member.name,
                        f"Special device/FIFO entry forbidden in tar archive: {member.name!r}",
                    )

                if member.issym() or member.islnk():
                    if not allow_safe_symlinks:
                        raise ArchiveSecurityError(
                            "SYMLINK_ESCAPE",
                            member.name,
                            f"Symlink/hardlink entry forbidden in tar archive: {member.name!r}",
                        )
                    # Even if mapped away, validate link target security first.
                    if member.linkname.startswith(("/", "\\")):
                        raise ArchiveSecurityError(
                            "SYMLINK_ESCAPE",
                            member.name,
                            (
                                f"Absolute link target forbidden: "
                                f"{member.name!r} -> {member.linkname!r}"
                            ),
                        )

                if not rel_posix or member.isdir():
                    continue

                mapped = map_path_fn(rel_posix) if map_path_fn is not None else rel_posix
                if mapped is None:
                    continue

                target = _resolve_safe_destination(dest_root, mapped, member=member.name)
                target.parent.mkdir(parents=True, exist_ok=True)

                if member.issym():
                    _validate_symlink_target(
                        dest_root,
                        target,
                        member.linkname,
                        member=member.name,
                        is_hardlink=False,
                    )
                    if target.exists() or target.is_symlink():
                        target.unlink()
                    os.symlink(member.linkname, target)
                    extracted.append(target)
                    continue

                if member.islnk():
                    _validate_symlink_target(
                        dest_root,
                        target,
                        member.linkname,
                        member=member.name,
                        is_hardlink=True,
                    )
                    # Resolve hardlink via mapped path if applicable
                    link_rel = _validate_and_normalize_member_path(
                        member.linkname,
                        strip_components=strip_components,
                    )
                    mapped_link = map_path_fn(link_rel) if map_path_fn is not None else link_rel
                    if mapped_link is None:
                        continue
                    link_src = _resolve_safe_destination(
                        dest_root, mapped_link, member=member.name
                    )
                    if link_src.is_file():
                        if target.exists() or target.is_symlink():
                            target.unlink()
                        shutil.copy2(link_src, target)
                        extracted.append(target)
                    continue

                if not member.isreg():
                    continue

                src_fh = tf.extractfile(member)
                if src_fh is None:
                    continue
                if target.is_symlink():
                    target.unlink()
                with src_fh, target.open("wb") as dst_fh:
                    shutil.copyfileobj(src_fh, dst_fh, length=65_536)

                if os.name == "posix" and member.mode:
                    os.chmod(target, stat.S_IMODE(member.mode) & 0o755)
                extracted.append(target)
    except tarfile.TarError as exc:
        raise MaacpError(
            ErrorCode.UPSTREAM_ERROR,
            f"Corrupted tar archive {src.name}: {exc}",
            details={"path": str(src)},
        ) from exc
    return extracted


def clear_macos_quarantine(
    target_dir: Path,
    *,
    runner: CommandRunner | None = None,
) -> bool:
    """Remove `com.apple.quarantine` extended attribute recursively on macOS.

    Returns True if `xattr` ran cleanly (or attribute was absent), False if unavailable.
    """
    exec_fn = runner or _default_runner
    if runner is None and sys.platform != "darwin":
        return False

    try:
        result = exec_fn(["xattr", "-dr", "com.apple.quarantine", str(target_dir)])
    except FileNotFoundError:
        logger.debug("xattr command not found; skipping quarantine removal")
        return False
    except subprocess.TimeoutExpired:
        logger.warning("xattr timed out on %s", target_dir)
        return False

    if result.returncode == 0:
        logger.info("Cleared com.apple.quarantine on %s", target_dir)
        return True

    stderr_lower = (result.stderr or "").lower()
    if "no such xattr" in stderr_lower or "no such attribute" in stderr_lower:
        return True

    logger.warning(
        "xattr returned code %d on %s: %s",
        result.returncode,
        target_dir,
        (result.stderr or "").strip()[:200],
    )
    return False


def codesign_macos_libs(
    lib_dir: Path,
    *,
    force: bool = False,
    runner: CommandRunner | None = None,
) -> list[Path]:
    """Ad-hoc sign `*.dylib` files in `lib_dir` on macOS when needed (`codesign --force --sign -`).

    If `force=False`, each `.dylib` is first checked with `codesign --verify` and only
    re-signed when verification fails. If `force=True`, all `.dylib` files are ad-hoc signed.
    """
    exec_fn = runner or _default_runner
    if runner is None and sys.platform != "darwin":
        return []

    if not lib_dir.is_dir():
        return []

    signed: list[Path] = []
    for dylib in sorted(lib_dir.glob("*.dylib")):
        if dylib.is_symlink():
            continue
        needs_sign = force
        if not needs_sign:
            try:
                verify = exec_fn(["codesign", "--verify", "--strict", str(dylib)])
                needs_sign = verify.returncode != 0
            except (FileNotFoundError, subprocess.TimeoutExpired):
                return signed

        if not needs_sign:
            continue

        try:
            res = exec_fn(["codesign", "--force", "--sign", "-", str(dylib)])
        except FileNotFoundError:
            logger.debug("codesign not available; skipping ad-hoc signing")
            return signed
        except subprocess.TimeoutExpired:
            logger.warning("codesign timed out on %s", dylib)
            continue

        if res.returncode == 0:
            signed.append(dylib)
            logger.info("Ad-hoc signed macOS library %s", dylib.name)
        else:
            logger.warning(
                "codesign failed on %s (rc=%d): %s",
                dylib.name,
                res.returncode,
                (res.stderr or "").strip()[:200],
            )
    return signed


def _make_core_path_mapper(spec: PlatformAssetSpec) -> PathMapper:
    """Create a selective path mapper extracting only shared libs -> `lib/` and `resource/`."""

    def _map(rel_posix: str) -> str | None:
        parts = rel_posix.split("/")
        filename = parts[-1]

        # Extract resource/** (including nested <prefix>/resource/** or share/.../resource/**)
        for idx, segment in enumerate(parts[:-1]):
            if segment == "resource":
                sub = "/".join(parts[idx + 1 :])
                if sub:
                    return f"resource/{sub}"
                return None

        # Extract native shared libraries into lib/ (skip GUI executables like *.exe, *.app)
        if spec.is_shared_lib_filename(filename):
            return f"lib/{filename}"

        return None

    return _map


def extract_core_archive(
    archive_path: Path,
    target_dir: Path,
    *,
    platform_spec: PlatformAssetSpec | None = None,
    run_macos_postprocess: bool | None = None,
    command_runner: CommandRunner | None = None,
) -> CoreExtractResult:
    """Selectively extract an MAA Core release archive into `target_dir/{lib,resource}`.

    Per ARCHITECTURE.md §7.1:
    - Only extracts shared libraries (`*.so*`, `*.dll`, `*.dylib`) into `lib/`.
    - Only extracts `resource/` into `resource/`.
    - Never extracts GUI executables (`MAA.exe`, etc.).
    - Rejects path traversal and escaping symlinks.
    - Runs macOS quarantine removal and ad-hoc signing when needed.
    """
    spec = platform_spec or resolve_platform_spec()
    dest = Path(target_dir)
    lib_dir = dest / "lib"
    resource_dir = dest / "resource"
    lib_dir.mkdir(parents=True, exist_ok=True)
    resource_dir.mkdir(parents=True, exist_ok=True)

    # Linux/macOS tarballs may legitimately contain relative .so/.dylib symlinks inside lib/.
    allow_symlinks = spec.os_name in ("linux", "macos") and _is_tar_archive(archive_path)

    extracted = extract_archive(
        archive_path,
        dest,
        strip_components=0,
        map_path_fn=_make_core_path_mapper(spec),
        allow_safe_symlinks=allow_symlinks,
    )

    resolved_lib_dir = lib_dir.resolve()
    resolved_res_dir = resource_dir.resolve()
    extracted_libs = tuple(
        sorted(p for p in extracted if p.parent.resolve() == resolved_lib_dir)
    )
    extracted_res_count = sum(
        1 for p in extracted if p.resolve().is_relative_to(resolved_res_dir)
    )

    should_macos = (
        run_macos_postprocess
        if run_macos_postprocess is not None
        else (sys.platform == "darwin" and spec.os_name == "macos")
    )
    quarantine_cleared = False
    codesigned: list[Path] = []
    if should_macos:
        quarantine_cleared = clear_macos_quarantine(dest, runner=command_runner)
        codesigned = codesign_macos_libs(lib_dir, force=False, runner=command_runner)

    return CoreExtractResult(
        target_dir=dest,
        lib_dir=lib_dir,
        resource_dir=resource_dir,
        extracted_libs=extracted_libs,
        extracted_resource_files=extracted_res_count,
        quarantine_cleared=quarantine_cleared,
        codesigned_libs=tuple(codesigned),
    )


__all__ = [
    "ArchiveSecurityError",
    "CommandRunner",
    "CoreExtractResult",
    "PathMapper",
    "clear_macos_quarantine",
    "codesign_macos_libs",
    "extract_archive",
    "extract_core_archive",
]
