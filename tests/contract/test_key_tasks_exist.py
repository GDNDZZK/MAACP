# SPDX-License-Identifier: AGPL-3.0-only
"""Contract tests for `maacp.tasks.key_tasks` structure and resource existence checks.

Aligned with MCP_SPEC.md §5.3 and IMPLEMENTATION_PLAN.md §6 V10:
- Offline tests verify key-task prefix table completeness, consistency with `TaskRegistry`
  and task-module `KEY_TASKS` tables, and `validate_key_tasks()` behavior against
  complete, partial, and empty mock resource directories.
- Optional local-installation test validates real installed MaaResource `tasks/**/*.json`
  when present on the host (or specified via `MAACP_TEST_RESOURCE_DIR`).
- Nightly `@pytest.mark.live_github` test fetches upstream `MaaResource` task JSONs
  from GitHub and verifies core stable key-task prefixes exist upstream.
"""

from __future__ import annotations

import importlib
import json
import os
from pathlib import Path
from typing import Any

import pytest

from maacp.errors import WarningCode
from maacp.gamedata.battle_data import iter_resource_dirs
from maacp.paths import Paths
from maacp.tasks.base import ALL_TASK_TYPES
from maacp.tasks.key_tasks import (
    KEY_TASKS_BY_TYPE,
    all_key_task_prefixes,
    collect_resource_task_names,
    match_key_task_group,
    matches_any_prefix,
    validate_key_tasks,
)
from maacp.tasks.registry import build_default_registry

EXPECTED_KEY_TASK_TYPES: frozenset[str] = frozenset(
    {
        "StartUp",
        "Fight",
        "Recruit",
        "Infrast",
        "Mall",
        "Award",
        "Roguelike",
        "Reclamation",
        "OperProgress",
        "StrongholdProtocol",
    }
)

# Stable core key-task groups expected in every real MaaResource installation
STABLE_CORE_GROUPS: tuple[tuple[str, str], ...] = (
    ("StartUp", "start_game"),
    ("Fight", "start_battle"),
    ("Fight", "medicine_confirm"),
    ("Fight", "stone_confirm"),
    ("Recruit", "recruit_confirm"),
    ("Infrast", "dorm_double_confirm"),
    ("Roguelike", "start_explore"),
    ("Roguelike", "mission_completed"),
    ("Roguelike", "mission_failed"),
    ("Roguelike", "abandon"),
    ("Roguelike", "invest_confirm"),
)

TASK_MODULES_WITH_KEY_TASKS: tuple[tuple[str, str], ...] = (
    ("StartUp", "maacp.tasks.startup"),
    ("Fight", "maacp.tasks.fight"),
    ("Recruit", "maacp.tasks.recruit"),
    ("Infrast", "maacp.tasks.infrast"),
    ("Mall", "maacp.tasks.mall"),
    ("Award", "maacp.tasks.award"),
    ("Roguelike", "maacp.tasks.roguelike"),
    ("Reclamation", "maacp.tasks.reclamation"),
    ("StrongholdProtocol", "maacp.tasks.stronghold_protocol"),
)


# ---------------------------------------------------------------------------
# Offline structural & mock-resource contract tests
# ---------------------------------------------------------------------------


def test_key_tasks_table_structure_and_registry_alignment() -> None:
    """Verify `KEY_TASKS_BY_TYPE` is structurally complete and aligned with `TaskRegistry`."""
    registry = build_default_registry(strict=True)
    assert set(KEY_TASKS_BY_TYPE.keys()) == EXPECTED_KEY_TASK_TYPES

    for task_type, groups in KEY_TASKS_BY_TYPE.items():
        assert task_type in ALL_TASK_TYPES
        assert registry.has(task_type)
        assert isinstance(groups, dict) and len(groups) >= 1

        seen_prefixes: list[str] = []
        for group_name, prefixes in groups.items():
            assert isinstance(group_name, str) and group_name.strip() == group_name and group_name
            assert isinstance(prefixes, tuple) and len(prefixes) >= 1
            for prefix in prefixes:
                assert isinstance(prefix, str) and prefix.strip() == prefix and prefix
                assert not prefix.startswith("$"), f"Invalid JSON meta prefix: {prefix!r}"
                seen_prefixes.append(prefix)

        # No duplicate prefixes within a task's key-task table
        assert len(seen_prefixes) == len(set(seen_prefixes)), (
            f"Duplicate prefixes in KEY_TASKS_BY_TYPE[{task_type!r}]: {seen_prefixes}"
        )
        assert all_key_task_prefixes(task_type) == tuple(seen_prefixes)

    # Verify matching helpers handle exact, suffixed, empty, and non-matching task names
    assert matches_any_prefix("StartGame", ("StartGame",)) is True
    assert matches_any_prefix("StartGame@Official", ("StartGame",)) is True
    assert matches_any_prefix("", ("StartGame",)) is False
    assert matches_any_prefix("OtherTask", ("StartGame",)) is False
    assert match_key_task_group("MedicineConfirm@CN", KEY_TASKS_BY_TYPE["Fight"]) == (
        "medicine_confirm"
    )
    assert match_key_task_group("UnknownTask", KEY_TASKS_BY_TYPE["Fight"]) is None


def test_module_key_tasks_tables_are_well_formed_and_overlap() -> None:
    """Verify per-module `KEY_TASKS` exports are well-formed and consistent with `key_tasks.py`."""
    for task_type, module_name in TASK_MODULES_WITH_KEY_TASKS:
        mod = importlib.import_module(module_name)
        mod_table = getattr(mod, "KEY_TASKS", None)
        assert isinstance(mod_table, dict) and len(mod_table) >= 1, (
            f"{module_name} missing non-empty KEY_TASKS mapping"
        )
        central_prefixes = set(all_key_task_prefixes(task_type))
        mod_prefixes: set[str] = set()
        for group_name, prefixes in mod_table.items():
            assert isinstance(group_name, str) and group_name
            assert isinstance(prefixes, tuple) and len(prefixes) >= 1
            for prefix in prefixes:
                assert isinstance(prefix, str) and prefix
                mod_prefixes.add(prefix)

        # Every module's KEY_TASKS must share at least one canonical prefix with KEY_TASKS_BY_TYPE
        assert central_prefixes & mod_prefixes, (
            f"{module_name}.KEY_TASKS has zero prefix overlap with KEY_TASKS_BY_TYPE[{task_type!r}]"
        )


def test_validate_key_tasks_against_complete_mock_resource_tree(tmp_path: Path) -> None:
    """Mock resource containing all expected key-task prefixes produces zero missing warnings."""
    res_dir = tmp_path / "resource"
    tasks_dir = res_dir / "tasks"
    nested_dir = tasks_dir / "activity"
    nested_dir.mkdir(parents=True)

    # Split entries across top-level tasks.json, tasks/core.json, and nested tasks/activity/*.json
    all_groups = [
        (task_type, group_name, prefixes[0])
        for task_type, groups in KEY_TASKS_BY_TYPE.items()
        for group_name, prefixes in groups.items()
    ]
    mid = len(all_groups) // 2

    # Top-level tasks.json includes $schema meta-key (must be ignored) plus first entry
    top_payload: dict[str, Any] = {
        "$schema": "https://example.invalid/maa_tasks_schema.json",
        f"{all_groups[0][2]}@Top": {},
    }
    (res_dir / "tasks.json").write_text(json.dumps(top_payload), encoding="utf-8")

    # tasks/core.json covers first half
    core_payload = {f"{prefix}@Core": {} for _, _, prefix in all_groups[1:mid]}
    (tasks_dir / "core.json").write_text(json.dumps(core_payload), encoding="utf-8")

    # tasks/activity/events.json covers second half
    nested_payload = {prefix: {} for _, _, prefix in all_groups[mid:]}
    (nested_dir / "events.json").write_text(json.dumps(nested_payload), encoding="utf-8")

    # Malformed JSON file should be skipped gracefully without crashing
    (tasks_dir / "corrupt.json").write_text("{not valid json", encoding="utf-8")

    names, scanned = collect_resource_task_names(resource_dirs=[res_dir])
    assert "$schema" not in names
    assert len(scanned) == 3
    assert len(names) == len(all_groups)

    result = validate_key_tasks(resource_dirs=[res_dir])
    assert result.resources_loaded is True
    assert result.total_resource_tasks == len(all_groups)
    assert result.missing == []
    assert result.warnings == []

    for task_type, groups in KEY_TASKS_BY_TYPE.items():
        for group_name in groups:
            assert result.is_group_available(task_type, group_name) is True


def test_validate_key_tasks_detects_missing_groups_and_emits_warnings(tmp_path: Path) -> None:
    """Missing key-task prefixes emit `KEY_TASK_MISSING` warnings and mark groups unavailable."""
    res_dir = tmp_path / "partial_resource"
    tasks_dir = res_dir / "tasks"
    tasks_dir.mkdir(parents=True)

    # Provide only StartUp and Fight prefixes; omit Mall, Award, StrongholdProtocol, etc.
    (tasks_dir / "minimal.json").write_text(
        json.dumps(
            {
                "StartGame": {},
                "AccountManager_Switch": {},
                "StartButton2": {},
                "MedicineConfirm": {},
                "StoneConfirm": {},
            }
        ),
        encoding="utf-8",
    )

    result = validate_key_tasks(resource_dirs=[res_dir])
    assert result.resources_loaded is True
    assert result.is_group_available("StartUp", "start_game") is True
    assert result.is_group_available("Fight", "start_battle") is True
    assert result.is_group_available("Mall", "credit_fight") is False
    assert result.is_group_available("StrongholdProtocol", "win") is False
    assert "credit_fight" in result.missing_groups_for("Mall")

    mall_warnings = result.warnings_for_type("Mall")
    assert len(mall_warnings) == len(KEY_TASKS_BY_TYPE["Mall"])
    assert all(w["code"] == WarningCode.KEY_TASK_MISSING.value for w in mall_warnings)
    assert result.warnings_for_type("Fight") == []


def test_validate_key_tasks_empty_resource_dir_emits_no_spurious_warnings(tmp_path: Path) -> None:
    """Before MaaResource is installed, validation returns `resources_loaded=False` cleanly."""
    empty_dir = tmp_path / "empty_resource"
    empty_dir.mkdir(parents=True)

    result = validate_key_tasks(resource_dirs=[empty_dir])
    assert result.resources_loaded is False
    assert result.scanned_files == []
    assert result.total_resource_tasks == 0
    assert result.missing == []
    assert result.warnings == []
    assert result.is_group_available("Fight", "start_battle") is True


# ---------------------------------------------------------------------------
# Optional real installed MaaResource verification
# ---------------------------------------------------------------------------


def _resolve_real_resource_dirs() -> list[Path]:
    env_dir = os.environ.get("MAACP_TEST_RESOURCE_DIR", "").strip()
    if env_dir:
        candidate = Path(env_dir)
        return [candidate] if candidate.is_dir() else []

    return iter_resource_dirs(Paths.resolve())


def test_installed_real_maa_resource_key_tasks_exist() -> None:
    """Validate key tasks against real installed MaaResource when present on this host."""
    resource_dirs = _resolve_real_resource_dirs()
    if not resource_dirs:
        pytest.skip(
            "No installed MaaResource found (set MAACP_TEST_RESOURCE_DIR or run `maacp install`)"
        )

    result = validate_key_tasks(resource_dirs=resource_dirs)
    if not result.resources_loaded:
        pytest.skip(f"No tasks/**/*.json found under {resource_dirs}")

    assert result.total_resource_tasks > 0
    missing_core = [
        f"{task_type}.{group}"
        for task_type, group in STABLE_CORE_GROUPS
        if not result.is_group_available(task_type, group)
    ]
    assert not missing_core, (
        f"Stable core key tasks missing from installed MaaResource {resource_dirs}: {missing_core}"
    )


# ---------------------------------------------------------------------------
# Nightly upstream MaaResource check (`@pytest.mark.live_github`)
# ---------------------------------------------------------------------------


@pytest.mark.live_github
@pytest.mark.asyncio
async def test_live_github_maa_resource_core_key_tasks_exist() -> None:
    """Check upstream `MaaResource` main branch `tasks.json` / `tasks/**/*.json` for core keys."""
    importlib.import_module("maacp.daemon.services")
    from maacp.core.install.github import MAA_RESOURCE_REPO, GitHubClient

    async with GitHubClient() as client:
        commit = await client.get_latest_commit(MAA_RESOURCE_REPO, branch="main")
        tree_url = (
            f"{client._api_base}/repos/{MAA_RESOURCE_REPO}/git/trees/{commit.sha}?recursive=1"
        )
        tree_payload = await client._request_json(
            tree_url,
            context=f"listing {MAA_RESOURCE_REPO} tree at {commit.short_sha}",
        )
        assert isinstance(tree_payload, dict)
        entries = tree_payload.get("tree", [])
        assert isinstance(entries, list)

        # Locate canonical CN resource task JSON files in upstream MaaResource
        task_json_paths = [
            str(item["path"])
            for item in entries
            if isinstance(item, dict)
            and item.get("type") == "blob"
            and isinstance(item.get("path"), str)
            and (
                item["path"] == "cache/resource/tasks.json"
                or item["path"] == "resource/tasks.json"
                or (
                    item["path"].startswith(("cache/resource/tasks/", "resource/tasks/"))
                    and item["path"].endswith(".json")
                )
            )
        ]
        assert task_json_paths, (
            f"Could not locate resource task JSON files in {MAA_RESOURCE_REPO}@{commit.short_sha}"
        )

        # Fetch up to 25 task JSON files (preferring tasks.json and core tasks/*.json)
        task_names: set[str] = set()
        for rel_path in sorted(task_json_paths)[:25]:
            raw = await client.get_raw_file(MAA_RESOURCE_REPO, commit.sha, rel_path)
            parsed = json.loads(raw.decode("utf-8"))
            if isinstance(parsed, dict):
                for key in parsed:
                    if isinstance(key, str) and key and not key.startswith("$"):
                        task_names.add(key)

    assert len(task_names) > 0
    missing_core: list[str] = []
    for task_type, group in STABLE_CORE_GROUPS:
        prefixes = KEY_TASKS_BY_TYPE[task_type][group]
        if not any(matches_any_prefix(name, prefixes) for name in task_names):
            missing_core.append(f"{task_type}.{group} ({', '.join(prefixes)})")

    assert not missing_core, (
        f"Core key tasks missing from upstream {MAA_RESOURCE_REPO}@{commit.short_sha}: "
        f"{missing_core}"
    )
