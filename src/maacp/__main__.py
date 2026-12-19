# SPDX-License-Identifier: AGPL-3.0-only
"""Module execution entry point for `python -m maacp`."""

from __future__ import annotations

import sys


def _run() -> int:
    try:
        from maacp.cli.main import main
    except ImportError as exc:
        sys.stderr.write(
            f"MAACP CLI is not yet installed in this workspace ({exc}).\n"
        )
        return 1
    result = main(standalone_mode=True)
    return int(result) if isinstance(result, int) else 0


if __name__ == "__main__":
    raise SystemExit(_run())
