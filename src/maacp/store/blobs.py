# SPDX-License-Identifier: AGPL-3.0-only
"""Filesystem blob storage under `<MAACP_HOME>/data/blobs/<kind>/<ref>.json`."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
from typing import Any

from maacp.util.atomic import atomic_write_bytes


def canonical_json_bytes(data: Any) -> bytes:
    """Serialize JSON deterministically for hashing and blob persistence."""
    return json.dumps(
        data,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    ).encode("utf-8")


def sha256_hex(data: bytes) -> str:
    """Return lowercase hexadecimal SHA-256 digest of `data`."""
    return hashlib.sha256(data).hexdigest()


class BlobStore:
    """Manages immutable/atomic blob files grouped by `kind`."""

    def __init__(self, blobs_dir: Path) -> None:
        self._blobs_dir = Path(blobs_dir)
        self._blobs_dir.mkdir(parents=True, exist_ok=True)

    @property
    def root(self) -> Path:
        return self._blobs_dir

    def path_for(self, kind: str, ref: str, *, ext: str = ".json") -> Path:
        safe_kind = kind.strip("/\\")
        if not safe_kind or ".." in safe_kind:
            raise ValueError(f"Invalid blob kind: {kind!r}")
        if "/" in ref or "\\" in ref or ".." in ref:
            raise ValueError(f"Invalid ref filename: {ref!r}")
        suffix = ext if ext.startswith(".") or ext == "" else f".{ext}"
        return self._blobs_dir / safe_kind / f"{ref}{suffix}"

    def write_bytes(
        self,
        kind: str,
        ref: str,
        payload: bytes,
        *,
        ext: str = ".bin",
    ) -> tuple[Path, str]:
        """Atomically persist raw bytes and return `(path, sha256)`."""
        target = self.path_for(kind, ref, ext=ext)
        digest = sha256_hex(payload)
        atomic_write_bytes(target, payload)
        return target, digest

    def write_json(self, kind: str, ref: str, data: Any) -> tuple[Path, str]:
        """Atomically persist JSON payload and return `(path, sha256)`."""
        raw = canonical_json_bytes(data)
        target = self.path_for(kind, ref, ext=".json")
        digest = sha256_hex(raw)
        atomic_write_bytes(target, raw)
        return target, digest

    def read_bytes(self, blob_path: Path | str) -> bytes:
        return Path(blob_path).read_bytes()

    def read_json(self, blob_path: Path | str) -> Any:
        raw = self.read_bytes(blob_path)
        return json.loads(raw.decode("utf-8"))

    def delete(self, blob_path: Path | str) -> bool:
        target = Path(blob_path)
        try:
            target.unlink()
            return True
        except FileNotFoundError:
            return False


__all__ = ["BlobStore", "canonical_json_bytes", "sha256_hex"]
