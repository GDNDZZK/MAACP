# SPDX-License-Identifier: AGPL-3.0-only
"""Cross-platform atomic file writes and secure permission helpers."""

from __future__ import annotations

import contextlib
import json
import os
import tempfile
from pathlib import Path
from typing import Any


def set_secure_permissions(path: Path, mode: int = 0o600) -> None:
    """Apply restrictive POSIX permissions (default `0o600`); no-op on Windows."""
    if os.name == "posix":
        os.chmod(path, mode)


def atomic_write_bytes(
    path: Path,
    data: bytes,
    *,
    mode: int | None = None,
    fsync: bool = True,
) -> Path:
    """Atomically write `data` to `path` via a same-directory temp file + `os.replace`.

    On POSIX, if `mode` is provided (e.g. `0o600` for secret tokens), the mode is
    applied to the temporary file before replacing the target so the file is never
    exposed with looser permissions.
    """
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)

    fd, tmp_name = tempfile.mkstemp(
        prefix=f".{target.name}.",
        suffix=".tmp",
        dir=str(target.parent),
    )
    tmp_path = Path(tmp_name)
    try:
        if mode is not None and os.name == "posix":
            os.fchmod(fd, mode)
        with os.fdopen(fd, "wb") as fh:
            fh.write(data)
            fh.flush()
            if fsync:
                os.fsync(fh.fileno())
        os.replace(tmp_path, target)
        if mode is not None and os.name == "posix":
            os.chmod(target, mode)
    except BaseException:
        with contextlib.suppress(OSError):
            tmp_path.unlink(missing_ok=True)
        raise
    return target


def atomic_write_text(
    path: Path,
    text: str,
    *,
    encoding: str = "utf-8",
    mode: int | None = None,
    fsync: bool = True,
) -> Path:
    """Atomically write UTF-8 text to `path`."""
    return atomic_write_bytes(
        path,
        text.encode(encoding),
        mode=mode,
        fsync=fsync,
    )


def atomic_write_json(
    path: Path,
    obj: Any,
    *,
    indent: int | None = 2,
    mode: int | None = None,
    fsync: bool = True,
) -> Path:
    """Atomically write a JSON-serializable object to `path`."""
    text = json.dumps(obj, ensure_ascii=False, indent=indent) + "\n"
    return atomic_write_text(path, text, mode=mode, fsync=fsync)


__all__ = [
    "atomic_write_bytes",
    "atomic_write_json",
    "atomic_write_text",
    "set_secure_permissions",
]
