# SPDX-License-Identifier: AGPL-3.0-only
"""Click CLI commands under `maacp skills` (`export`).

Exports all 13 bundled MAACP Agent Skills from packaged `maacp/_skills/`
(or repository `skills/` during editable development) into a target directory.
"""

from __future__ import annotations

import json
import shutil
from pathlib import Path
from typing import Any

import click

from maacp.errors import CliExitCode, ErrorCode, MaacpError


def locate_skills_source() -> Path:
    """Locate the directory containing all bundled MAACP skill folders.

    Checks packaged `maacp/_skills` first, then falls back to repository `skills/`.
    """
    pkg_root = Path(__file__).resolve().parent.parent
    candidates = [
        pkg_root / "_skills",
        pkg_root.parent.parent / "skills",
    ]
    for candidate in candidates:
        if candidate.is_dir() and any(
            (child / "SKILL.md").is_file() for child in candidate.iterdir() if child.is_dir()
        ):
            return candidate
    raise MaacpError(
        ErrorCode.INTERNAL,
        "Bundled MAACP skills directory could not be located",
        details={"searched": [str(c) for c in candidates]},
        hint="请确认 MAACP 包安装完整（包含 maacp/_skills 或仓库根目录 skills/）。",
    )


def list_bundled_skills(source_dir: Path | None = None) -> list[Path]:
    """Return sorted list of skill directories containing `SKILL.md`."""
    src = source_dir or locate_skills_source()
    return sorted(
        (child for child in src.iterdir() if child.is_dir() and (child / "SKILL.md").is_file()),
        key=lambda p: p.name,
    )


def export_skills(
    dest: str | Path,
    *,
    overwrite: bool = False,
    source_dir: Path | None = None,
) -> dict[str, Any]:
    """Copy all bundled MAACP skills into `dest`, preserving references and examples."""
    src = source_dir or locate_skills_source()
    skill_dirs = list_bundled_skills(src)
    if not skill_dirs:
        raise MaacpError(
            ErrorCode.INTERNAL,
            f"No skills found in {src}",
            details={"source": str(src)},
        )

    dest_path = Path(dest).expanduser().resolve()
    dest_path.mkdir(parents=True, exist_ok=True)

    if not overwrite:
        existing = [d.name for d in skill_dirs if (dest_path / d.name).exists()]
        if existing:
            raise MaacpError(
                ErrorCode.SCHEMA_INVALID,
                f"Destination already contains skill(s): {', '.join(existing)}",
                details={"destination": str(dest_path), "existing": existing},
                hint="传入 `--overwrite` 覆盖已有同名 Skill 目录，或选择新的目标目录。",
            )

    exported: list[str] = []
    for skill_dir in skill_dirs:
        target = dest_path / skill_dir.name
        if target.exists() and overwrite:
            shutil.rmtree(target)
        shutil.copytree(skill_dir, target)
        exported.append(skill_dir.name)

    return {
        "ok": True,
        "source": str(src),
        "destination": str(dest_path),
        "count": len(exported),
        "skills": exported,
    }


@click.group(name="skills")
def skills_group() -> None:
    """Manage bundled MAACP Agent Skills."""


@skills_group.command(name="export")
@click.argument("dest", type=click.Path(path_type=Path))
@click.option(
    "--overwrite",
    is_flag=True,
    default=False,
    help="Overwrite existing skill directories in the destination.",
)
@click.option(
    "--json",
    "json_output",
    is_flag=True,
    default=False,
    help="Emit machine-readable JSON output.",
)
def skills_export_cmd(
    dest: Path,
    overwrite: bool,
    json_output: bool,
) -> None:
    """Export all bundled MAACP Agent Skills into DEST."""
    try:
        result = export_skills(dest, overwrite=overwrite)
    except MaacpError as exc:
        if json_output:
            click.echo(json.dumps(exc.to_envelope(), ensure_ascii=False, indent=2), err=True)
        else:
            click.echo(f"Error [{exc.code.value}]: {exc.message}", err=True)
            if exc.hint:
                click.echo(f"Hint: {exc.hint}", err=True)
        code = (
            int(CliExitCode.USAGE)
            if exc.code == ErrorCode.SCHEMA_INVALID
            else int(CliExitCode.ERROR)
        )
        raise SystemExit(code) from exc

    if json_output:
        click.echo(json.dumps(result, ensure_ascii=False, indent=2))
    else:
        click.echo(f"Exported {result['count']} MAACP skill(s) to {result['destination']}:")
        for name in result["skills"]:
            click.echo(f"  - {name}")


skills = skills_group

__all__ = [
    "export_skills",
    "list_bundled_skills",
    "locate_skills_source",
    "skills",
    "skills_export_cmd",
    "skills_group",
]
