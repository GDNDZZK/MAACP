# SPDX-License-Identifier: AGPL-3.0-only
"""Vendored upstream MAA JSON Schemas (AGPL-3.0-only; see NOTICE)."""

from __future__ import annotations

from importlib import resources
from pathlib import Path

VENDOR_DIR = Path(__file__).resolve().parent


def vendor_schema_path(name: str) -> Path:
    """Return the filesystem path to a vendored schema file by filename."""
    candidate = VENDOR_DIR / name
    if candidate.is_file():
        return candidate
    with resources.as_file(resources.files("maacp.vendor").joinpath(name)) as path:
        return Path(path)


__all__ = ["VENDOR_DIR", "vendor_schema_path"]
