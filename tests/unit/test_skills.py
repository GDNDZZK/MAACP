# SPDX-License-Identifier: AGPL-3.0-only
"""Automated validation suite for all 13 self-contained MAACP Agent Skills."""

from __future__ import annotations

import itertools
import json
import re
from pathlib import Path
from typing import Any

import pytest
import yaml
from jsonschema import Draft7Validator

from maacp.tasks.base import ALL_TASK_TYPES
from maacp.tasks.policy import (
    GACHA_TASK_NAMES,
    POLICY_DEVICE_CONTROL_EXTRA,
    POLICY_STONE_GACHA,
    POLICY_UNTRUSTED_AUTHOR_TEXT,
)
from maacp.vendor import vendor_schema_path

REPO_ROOT = Path(__file__).resolve().parents[2]
SKILLS_DIR = REPO_ROOT / "skills"

# Exact 13 skill directories required by docs/IMPLEMENTATION_PLAN.md §1 and MCP_SPEC.md §10
EXPECTED_SKILLS: tuple[str, ...] = (
    "maacp-quickstart",
    "maacp-policy",
    "maacp-daily-routine",
    "maacp-fight-planning",
    "maacp-recruit",
    "maacp-infrast-scheduling",
    "maacp-copilot-prts",
    "maacp-roguelike",
    "maacp-reclamation-stronghold",
    "maacp-box-depot-growth",
    "maacp-device-fallback",
    "maacp-troubleshooting",
    "maacp-daemon-ops",
)

# Expected companion references/ and examples/ per IMPLEMENTATION_PLAN.md §1
EXPECTED_COMPANION_FILES: tuple[str, ...] = (
    "maacp-fight-planning/references/stage-rules.md",
    "maacp-recruit/references/tag-strategy.md",
    "maacp-infrast-scheduling/references/infra-schema-guide.md",
    "maacp-copilot-prts/references/fit-and-fallback.md",
    "maacp-roguelike/references/themes-and-modes.md",
    "maacp-device-fallback/references/popups.md",
    "maacp-troubleshooting/references/emulators.md",
    "maacp-troubleshooting/references/error-codes.md",
)

EXPECTED_EXAMPLE_DIRS: tuple[str, ...] = (
    "maacp-daily-routine/examples",
    "maacp-infrast-scheduling/examples",
)

# Skills that MUST contain verbatim POLICY_STONE_GACHA in their opening section
POLICY_REQUIRED_SKILLS: tuple[str, ...] = (
    "maacp-policy",
    "maacp-quickstart",
    "maacp-daily-routine",
    "maacp-fight-planning",
    "maacp-device-fallback",
)

# Canonical 26 MCP tools from docs/MCP_SPEC.md §1
CANONICAL_MCP_TOOLS: frozenset[str] = frozenset(
    {
        # Group A: Device & Instance (5)
        "device_discover",
        "instance_connect",
        "instance_disconnect",
        "instance_status",
        "device_control",
        # Group B: MAA Tasks (2)
        "maa_task_schema",
        "maa_run",
        # Group C: Run Control (3)
        "run_wait",
        "run_stop",
        "run_update_params",
        # Group D: prts.plus (8)
        "prts_search",
        "prts_get",
        "prts_set_search",
        "prts_set_get",
        "prts_recommendations",
        "prts_comments",
        "prts_stage_resolve",
        "prts_user",
        # Group E: Toolbox (8)
        "copilot_validate",
        "infra_validate",
        "depot_export",
        "box_query",
        "stage_catalog",
        "item_lookup",
        "maa_update",
        "ref_read",
    }
)

# Known non-tool snake_case identifiers sharing tool prefixes (schema fields, filenames, etc.)
KNOWN_NON_TOOL_IDENTIFIERS: frozenset[str] = frozenset(
    {
        "box_ref",
        "box_keep_per_device",
        "copilot_count",
        "copilot_id",
        "copilot_ids",
        "copilot_json",
        "copilot_list",
        "copilot_ref",
        "copilot_refs",
        "depot_ref",
        "device_h",
        "device_uuid",
        "device_w",
        "infra_json",
        "infra_ref",
        "instance_defaults",
        "instance_id",
        "item_id",
        "item_index",
        "item_kinds",
        "maa_tasks_schema",
        "prts_cache",
        "prts_id",
        "run_id",
        "stage_count",
        "stage_id",
        "stage_name",
    }
)

# Forbidden external MCP / dependency references (case-insensitive substrings)
FORBIDDEN_EXTERNAL_REFS: tuple[str, ...] = (
    "mcp.penguin-stats.io",
    "3akhp/prts-mcp",
    "prts-mcp",
    "maaxyz/maamcp",
    "maamcp",
    "maa-cli",
    "penguin-stats-mcp",
)

JSON_FENCE_RE = re.compile(r"```json\s*\n(.*?)\n```", re.DOTALL)
TOOL_PREFIX_IDENT_RE = re.compile(
    r"(?<![A-Za-z0-9_./-])"
    r"((?:device|instance|maa|run|prts|copilot|infra|depot|box|stage|item|ref)_[a-z][a-z0-9_]*)"
    r"(?![A-Za-z0-9_-])"
)
RELATIVE_ASSET_RE = re.compile(r"`((?:references|examples)/[A-Za-z0-9_.-]+\.(?:md|json))`")


def _parse_frontmatter(skill_md: Path) -> tuple[dict[str, Any], str]:
    """Parse YAML frontmatter and return `(frontmatter_dict, markdown_body)`."""
    content = skill_md.read_text(encoding="utf-8")
    assert content.startswith("---\n"), f"{skill_md} must start with YAML frontmatter '---'"
    end_idx = content.find("\n---\n", 4)
    assert end_idx != -1, f"{skill_md} is missing closing frontmatter delimiter '---'"
    raw_yaml = content[4:end_idx]
    body = content[end_idx + 5 :]
    parsed = yaml.safe_load(raw_yaml)
    assert isinstance(parsed, dict), f"{skill_md} frontmatter must parse as a YAML mapping"
    return parsed, body


def _opening_section(body: str) -> str:
    """Return the opening section of a SKILL.md body (before the first '---' or '## ')."""
    lines = body.strip().splitlines()
    collected: list[str] = []
    for line in lines:
        if collected and (line.startswith("## ") or line.strip() == "---"):
            break
        collected.append(line)
    return "\n".join(collected)


def _iter_all_skill_markdown_files() -> list[Path]:
    return sorted(SKILLS_DIR.rglob("*.md"))


def _hhmm_to_minutes(value: str) -> int:
    hour_str, minute_str = value.split(":")
    return int(hour_str) * 60 + int(minute_str)


# ---------------------------------------------------------------------------
# 1. Directory Tree & Frontmatter Completeness
# ---------------------------------------------------------------------------


def test_exact_13_skills_and_companion_files_exist() -> None:
    assert SKILLS_DIR.is_dir(), "skills/ directory missing"
    assert not (SKILLS_DIR / ".gitkeep").exists(), "skills/.gitkeep should be deleted"

    actual_dirs = sorted(p.name for p in SKILLS_DIR.iterdir() if p.is_dir())
    assert actual_dirs == sorted(EXPECTED_SKILLS)
    assert len(actual_dirs) == 13

    stray_root_files = [p.name for p in SKILLS_DIR.iterdir() if p.is_file()]
    assert stray_root_files == [], f"Unexpected root files under skills/: {stray_root_files}"

    for skill_name in EXPECTED_SKILLS:
        skill_md = SKILLS_DIR / skill_name / "SKILL.md"
        assert skill_md.is_file(), f"Missing {skill_md}"
        assert skill_md.stat().st_size > 200, f"{skill_md} looks unexpectedly empty"

    for rel_path in EXPECTED_COMPANION_FILES:
        companion = SKILLS_DIR / rel_path
        assert companion.is_file(), f"Missing companion reference file: {rel_path}"
        assert companion.stat().st_size > 200, f"{rel_path} looks unexpectedly empty"

    for rel_dir in EXPECTED_EXAMPLE_DIRS:
        ex_dir = SKILLS_DIR / rel_dir
        assert ex_dir.is_dir(), f"Missing examples directory: {rel_dir}"
        json_files = sorted(ex_dir.glob("*.json"))
        assert len(json_files) >= 2, f"Expected >=2 example JSONs in {rel_dir}"


@pytest.mark.parametrize("skill_name", EXPECTED_SKILLS)
def test_skill_frontmatter_valid(skill_name: str) -> None:
    skill_md = SKILLS_DIR / skill_name / "SKILL.md"
    fm, body = _parse_frontmatter(skill_md)

    assert fm.get("name") == skill_name, f"Frontmatter name mismatch in {skill_md}"
    description = fm.get("description")
    assert isinstance(description, str) and len(description.strip()) >= 20, (
        f"Frontmatter description in {skill_md} must be a clear non-empty string"
    )
    assert body.strip(), f"{skill_md} markdown body must not be empty"

    # Every referenced relative asset (references/*.md, examples/*.json) must exist
    for rel_asset in RELATIVE_ASSET_RE.findall(body):
        asset_path = SKILLS_DIR / skill_name / rel_asset
        assert asset_path.is_file(), f"{skill_md} references missing asset: {rel_asset}"


# ---------------------------------------------------------------------------
# 2. Mandatory Policy & Compliance Text Checks
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("skill_name", POLICY_REQUIRED_SKILLS)
def test_mandatory_stone_gacha_policy_verbatim_in_opening(skill_name: str) -> None:
    skill_md = SKILLS_DIR / skill_name / "SKILL.md"
    _, body = _parse_frontmatter(skill_md)
    opening = _opening_section(body)
    assert POLICY_STONE_GACHA in opening, (
        f"{skill_md} must include verbatim POLICY_STONE_GACHA in its opening section"
    )


def test_device_fallback_and_policy_include_manual_click_constraint() -> None:
    for skill_name in ("maacp-policy", "maacp-device-fallback"):
        skill_md = SKILLS_DIR / skill_name / "SKILL.md"
        _, body = _parse_frontmatter(skill_md)
        opening = _opening_section(body)
        assert POLICY_DEVICE_CONTROL_EXTRA in opening, (
            f"{skill_md} opening must include verbatim POLICY_DEVICE_CONTROL_EXTRA"
        )


def test_untrusted_author_text_copyright_and_skland_compliance() -> None:
    policy_text = (SKILLS_DIR / "maacp-policy" / "SKILL.md").read_text(encoding="utf-8")
    copilot_text = (SKILLS_DIR / "maacp-copilot-prts" / "SKILL.md").read_text(encoding="utf-8")

    for label, text in (("maacp-policy", policy_text), ("maacp-copilot-prts", copilot_text)):
        assert POLICY_UNTRUSTED_AUTHOR_TEXT in text, (
            f"{label} must state verbatim untrusted author_text rule"
        )
        assert "版权" in text and "https://prts.plus/operation/{id}" in text, (
            f"{label} must remind about prts.plus author copyright and original URL"
        )
        assert "森空岛" in text and "官号评论区" in text, (
            f"{label} must prohibit promoting MAA on Skland / official account comments"
        )


# ---------------------------------------------------------------------------
# 3. Tool Reference Accuracy & Zero External MCP Drift
# ---------------------------------------------------------------------------


def test_all_referenced_mcp_tools_are_canonical_and_complete() -> None:
    assert len(CANONICAL_MCP_TOOLS) == 26
    seen_tools: set[str] = set()
    invalid_tool_calls: list[str] = []
    suspicious_identifiers: list[str] = []

    for md_file in _iter_all_skill_markdown_files():
        text = md_file.read_text(encoding="utf-8")
        rel = md_file.relative_to(REPO_ROOT)

        # 1) Validate structured JSON tool call examples: {"tool": "...", "arguments": {...}}
        for match in JSON_FENCE_RE.finditer(text):
            block = match.group(1).strip()
            try:
                payload = json.loads(block)
            except json.JSONDecodeError as exc:
                pytest.fail(f"Invalid JSON code block in {rel}: {exc}\n{block}")
            if isinstance(payload, dict) and "tool" in payload:
                tool_name = payload["tool"]
                if not isinstance(tool_name, str) or tool_name not in CANONICAL_MCP_TOOLS:
                    invalid_tool_calls.append(f"{rel}: tool={tool_name!r}")
                else:
                    seen_tools.add(tool_name)
                args = payload.get("arguments")
                assert isinstance(args, dict), f"{rel}: tool {tool_name} arguments must be object"

                if tool_name == "maa_run":
                    task_type = args.get("type")
                    assert task_type in ALL_TASK_TYPES, (
                        f"{rel}: maa_run uses unknown task type {task_type!r}"
                    )
                    params = args.get("params", {})
                    assert isinstance(params, dict)
                    if task_type == "Fight":
                        assert params.get("stone", 0) == 0, (
                            f"{rel}: Fight example must not set stone > 0"
                        )
                    if task_type == "Custom":
                        t_names = params.get("task_names", [])
                        assert not any(n in GACHA_TASK_NAMES for n in t_names), (
                            f"{rel}: Custom example must not invoke gacha tasks"
                        )

        # 2) Validate all inline tool-like identifiers (excluding URLs and known parameter names)
        for ident_match in TOOL_PREFIX_IDENT_RE.finditer(text):
            ident = ident_match.group(1)
            if ident in CANONICAL_MCP_TOOLS:
                seen_tools.add(ident)
            elif ident not in KNOWN_NON_TOOL_IDENTIFIERS:
                suspicious_identifiers.append(f"{rel}: {ident}")

    assert invalid_tool_calls == [], f"Unknown MCP tool calls: {invalid_tool_calls}"
    assert suspicious_identifiers == [], (
        f"Unrecognized tool-like identifiers (typo or hallucinated tool?): {suspicious_identifiers}"
    )

    missing_tools = sorted(CANONICAL_MCP_TOOLS - seen_tools)
    assert missing_tools == [], f"Canonical MCP tools not covered by any Skill: {missing_tools}"


def test_no_external_mcp_or_cli_dependency_guidance() -> None:
    violations: list[str] = []
    for path in sorted(SKILLS_DIR.rglob("*")):
        if not path.is_file():
            continue
        lowered = path.read_text(encoding="utf-8").lower()
        for forbidden in FORBIDDEN_EXTERNAL_REFS:
            if forbidden in lowered:
                violations.append(f"{path.relative_to(REPO_ROOT)} contains {forbidden!r}")
    assert violations == [], f"External MCP/CLI references found in skills/: {violations}"


# ---------------------------------------------------------------------------
# 4. Example JSON Validation (including maa-infra.schema.json)
# ---------------------------------------------------------------------------


def test_all_example_jsons_parse_cleanly() -> None:
    example_files = sorted(SKILLS_DIR.glob("*/examples/*.json"))
    assert len(example_files) >= 5
    for json_file in example_files:
        parsed = json.loads(json_file.read_text(encoding="utf-8"))
        assert isinstance(parsed, dict), f"{json_file} must be a JSON object"


def test_infrast_examples_validate_against_vendored_schema_and_semantics() -> None:
    schema_path = vendor_schema_path("maa-infra.schema.json")
    schema = json.loads(schema_path.read_text(encoding="utf-8"))
    validator = Draft7Validator(schema)

    infra_examples = sorted((SKILLS_DIR / "maacp-infrast-scheduling" / "examples").glob("*.json"))
    assert len(infra_examples) >= 3

    for ex_file in infra_examples:
        data = json.loads(ex_file.read_text(encoding="utf-8"))
        errors = sorted(validator.iter_errors(data), key=lambda e: list(e.absolute_path))
        assert errors == [], (
            f"{ex_file.name} failed maa-infra.schema.json validation: "
            + "; ".join(f"/{'/'.join(map(str, e.absolute_path))}: {e.message}" for e in errors)
        )

        # Semantic checks matching infra_validate: non-empty plans, non-overlapping HH:MM periods
        plans = data["plans"]
        assert isinstance(plans, list) and len(plans) >= 1
        intervals: list[tuple[int, int, str]] = []
        for plan in plans:
            for pair in plan.get("period", []):
                start_m = _hhmm_to_minutes(pair[0])
                end_m = _hhmm_to_minutes(pair[1])
                assert start_m < end_m, f"{ex_file.name}: invalid period range {pair}"
                intervals.append((start_m, end_m, plan.get("name", "")))
        intervals.sort(key=lambda item: item[0])
        for prev, curr in itertools.pairwise(intervals):
            assert prev[1] < curr[0], f"{ex_file.name}: overlapping periods {prev} and {curr}"


def test_daily_routine_examples_use_valid_tasks_and_zero_stone() -> None:
    daily_examples = sorted((SKILLS_DIR / "maacp-daily-routine" / "examples").glob("*.json"))
    assert len(daily_examples) >= 2

    for ex_file in daily_examples:
        data = json.loads(ex_file.read_text(encoding="utf-8"))
        steps = data.get("steps")
        assert isinstance(steps, list) and len(steps) >= 5
        for step in steps:
            assert isinstance(step, dict)
            task_type = step.get("type")
            assert task_type in ALL_TASK_TYPES, f"{ex_file.name}: invalid task type {task_type!r}"
            params = step.get("params", {})
            assert isinstance(params, dict)
            if task_type == "Fight":
                assert params.get("stone", 0) == 0, f"{ex_file.name}: Fight.stone must be 0"
