# SPDX-License-Identifier: AGPL-3.0-only
"""Contract tests for task schema coverage and upstream MAA schema drift detection.

Default (offline) tests validate:
1. Local vendored `src/maacp/vendor/maa_tasks_schema.json` (and `maa-infra.schema.json`)
   structural integrity and definition/property baselines against MAA v6.23.5.
2. Complete coverage of all 20 MaaCore task types in `TaskRegistry` (`ALL_TASK_TYPES`)
   against on-disk `src/maacp/tasks/schemas/<Type>.json` and the frozen MCP_SPEC.md §5.1
   field/mutability/extension contracts.
3. Cross-comparison helper between vendored/upstream `maa_tasks_schema.json` definitions
   and `TaskRegistry` schemas.

Live (`@pytest.mark.live_github`) tests fetch the latest stable MAA release's
`docs/maa_tasks_schema.json` (and `docs/maa-infra.schema.json`) and fail with a
structured field diff whenever upstream introduces or removes schema definitions/fields.
"""

from __future__ import annotations

import importlib
import json
from collections.abc import Mapping
from pathlib import Path
from typing import Any

import pytest
from jsonschema import Draft7Validator, Draft202012Validator

from maacp.tasks.base import ALL_TASK_TYPES
from maacp.tasks.policy import POLICY_STONE_GACHA
from maacp.tasks.registry import build_default_registry
from maacp.vendor import vendor_schema_path

REPO_ROOT = Path(__file__).resolve().parents[2]
TASK_SCHEMAS_DIR = REPO_ROOT / "src" / "maacp" / "tasks" / "schemas"

# Baseline definitions & properties of vendored `docs/maa_tasks_schema.json` (MAA v6.23.5)
VENDORED_MAA_TASKS_SCHEMA_FIELDS: dict[str, frozenset[str]] = {
    "Rectangle": frozenset(),
    "ParamsArray": frozenset(),
    "TaskNameList": frozenset(),
    "BaseTask": frozenset(
        {
            "action",
            "algorithm",
            "baseTask",
            "cache",
            "exceededNext",
            "highResolutionSwipeFix",
            "inputText",
            "maxTimes",
            "next",
            "onErrorNext",
            "postDelay",
            "preDelay",
            "rectMove",
            "reduceOtherTimes",
            "roi",
            "specialParams",
            "specificRect",
            "sub",
            "subErrorIgnored",
        }
    ),
    "JustReturnTask": frozenset(),
    "MatchTemplateTask": frozenset(
        {
            "colorScales",
            "colorWithClose",
            "maskRange",
            "method",
            "nmsDistance",
            "pureColor",
            "templThreshold",
            "template",
        }
    ),
    "OcrDetectTask": frozenset(
        {
            "binThreshold",
            "fullMatch",
            "isAscii",
            "ocrReplace",
            "orderBy",
            "text",
            "useRaw",
            "withoutDet",
        }
    ),
    "FeatureMatchTask": frozenset({"count", "detector", "ratio", "template"}),
}

# Canonical MCP_SPEC.md §5.1 / MAA v6.23.5 parameter field sets for all 20 task types
EXPECTED_TASK_FIELDS: dict[str, frozenset[str]] = {
    "StartUp": frozenset({"account_name", "client_type", "enable", "start_game_enabled"}),
    "CloseDown": frozenset({"client_type", "enable"}),
    "Fight": frozenset(
        {
            "DrGrandet",
            "client_type",
            "drops",
            "enable",
            "expiring_medicine",
            "medicine",
            "medicine_expire_days",
            "penguin_id",
            "report_to_penguin",
            "report_to_yituliu",
            "series",
            "server",
            "stage",
            "stone",
            "times",
            "yituliu_id",
        }
    ),
    "Recruit": frozenset(
        {
            "box_ref",
            "confirm",
            "enable",
            "expedite",
            "expedite_times",
            "extra_tags_mode",
            "first_tags",
            "level3_recruitment_permit_reserve",
            "penguin_id",
            "preserve_tags",
            "recruitment_time",
            "refresh",
            "report_to_penguin",
            "report_to_yituliu",
            "select",
            "server",
            "set_time",
            "skip_robot",
            "times",
            "yituliu_id",
        }
    ),
    "Infrast": frozenset(
        {
            "continue_training",
            "dorm_notstationed_enabled",
            "dorm_trust_enabled",
            "drones",
            "enable",
            "facility",
            "fiammetta_recovery_enabled",
            "fiammetta_targets",
            "filename",
            "infra_json",
            "infra_ref",
            "mode",
            "plan_index",
            "reception_clue_exchange",
            "reception_message_board",
            "reception_send_clue",
            "replenish",
            "threshold",
            "use_abyssal_hunter",
            "use_perception_information",
            "use_pinus_sylvestris",
            "use_worldly_plight",
        }
    ),
    "Mall": frozenset(
        {
            "blacklist",
            "buy_first",
            "credit_fight",
            "enable",
            "force_shopping_if_credit_full",
            "formation_index",
            "only_buy_discount",
            "reserve_max_credit",
            "shopping",
            "visit_friends",
        }
    ),
    "Award": frozenset(
        {
            "award",
            "enable",
            "mail",
            "mining",
            "orundum",
            "recruit",
            "signinevent",
            "specialaccess",
        }
    ),
    "Roguelike": frozenset(
        {
            "blackflow_cultivation_target",
            "blackflow_start_animals",
            "blackflow_start_reward_priority",
            "blackflow_start_rewards",
            "blackflow_start_utopia",
            "blackflow_strategy",
            "check_collapsal_paradigms",
            "collectible_mode_core_char_list",
            "collectible_mode_roles",
            "collectible_mode_shopping",
            "collectible_mode_squad",
            "collectible_mode_start_list",
            "core_char",
            "core_char_list",
            "deep_exploration_auto_iterate",
            "difficulty",
            "double_check_collapsal_paradigms",
            "enable",
            "expected_collapsal_paradigms",
            "find_playTime_target",
            "first_floor_foldartal",
            "investment_enabled",
            "investment_with_more_score",
            "investments_count",
            "mode",
            "monthly_squad_auto_iterate",
            "monthly_squad_check_comms",
            "only_start_with_elite_two",
            "refresh_trader_with_dice",
            "roles",
            "squad",
            "start_foldartal_list",
            "start_with_elite_two",
            "start_with_seed",
            "starts_count",
            "stop_at_final_boss",
            "stop_when_investment_full",
            "stop_at_max_level",
            "theme",
            "use_foldartal",
            "use_nonfriend_support",
            "use_support",
        }
    ),
    "Reclamation": frozenset(
        {
            "clear_store",
            "enable",
            "increment_mode",
            "mode",
            "num_craft_batches",
            "theme",
            "tools_to_craft",
        }
    ),
    "Copilot": frozenset(
        {
            "add_trust",
            "copilot_json",
            "copilot_list",
            "copilot_ref",
            "enable",
            "filename",
            "formation",
            "formation_index",
            "ignore_requirements",
            "loop_times",
            "support_unit_name",
            "support_unit_usage",
            "use_sanity_potion",
            "user_additional",
        }
    ),
    "SSSCopilot": frozenset({"copilot_json", "copilot_ref", "enable", "filename", "loop_times"}),
    "ParadoxCopilot": frozenset({"copilot_json", "copilot_ref", "enable", "filename", "list"}),
    "Depot": frozenset({"enable"}),
    "OperBox": frozenset({"enable"}),
    "Custom": frozenset({"enable", "params", "task_names"}),
    "SingleStep": frozenset({"details", "enable", "subtype", "type"}),
    "VideoRecognition": frozenset({"enable", "filename"}),
    "SwitchTheme": frozenset({"enable", "themes"}),
    "OperProgress": frozenset({"enable", "plans"}),
    "StrongholdProtocol": frozenset({"attempts", "enable", "mode", "runs", "target", "theme"}),
}

EXPECTED_MAACP_EXTENSIONS: dict[str, frozenset[str]] = {
    "Recruit": frozenset({"box_ref"}),
    "Infrast": frozenset({"infra_json", "infra_ref"}),
    "Copilot": frozenset({"copilot_json", "copilot_ref"}),
    "SSSCopilot": frozenset({"copilot_json", "copilot_ref"}),
    "ParadoxCopilot": frozenset({"copilot_json", "copilot_ref"}),
}


def extract_definition_fields(schema: Mapping[str, Any]) -> dict[str, frozenset[str]]:
    """Extract `{definition_name: frozenset(property_names)}` from a JSON Schema."""
    defs_raw = schema.get("definitions") or schema.get("$defs") or {}
    if not isinstance(defs_raw, Mapping):
        return {}
    result: dict[str, frozenset[str]] = {}
    for def_name, def_body in defs_raw.items():
        if not isinstance(def_name, str) or not isinstance(def_body, Mapping):
            continue
        props = def_body.get("properties")
        if isinstance(props, Mapping):
            result[def_name] = frozenset(str(k) for k in props)
        else:
            result[def_name] = frozenset()
    return result


def diff_field_maps(
    baseline: Mapping[str, frozenset[str]],
    current: Mapping[str, frozenset[str]],
) -> dict[str, Any]:
    """Compute structured drift diff between two `{section: fields}` mappings."""
    baseline_keys = set(baseline.keys())
    current_keys = set(current.keys())

    added_sections = sorted(current_keys - baseline_keys)
    removed_sections = sorted(baseline_keys - current_keys)

    field_diffs: dict[str, dict[str, list[str]]] = {}
    for section in sorted(baseline_keys & current_keys):
        added = sorted(current[section] - baseline[section])
        removed = sorted(baseline[section] - current[section])
        if added or removed:
            field_diffs[section] = {"added": added, "removed": removed}

    return {
        "added_sections": added_sections,
        "removed_sections": removed_sections,
        "field_diffs": field_diffs,
        "has_drift": bool(added_sections or removed_sections or field_diffs),
    }


def _load_vendored_json(name: str) -> dict[str, Any]:
    path = vendor_schema_path(name)
    assert path.is_file(), f"Missing vendored schema file: {name}"
    raw = json.loads(path.read_text(encoding="utf-8"))
    assert isinstance(raw, dict), f"Vendored schema {name} must be a JSON object"
    return raw


# ---------------------------------------------------------------------------
# Offline contract tests (run by default)
# ---------------------------------------------------------------------------


def test_vendored_maa_tasks_schema_is_valid_and_matches_baseline() -> None:
    """Validate local vendored `maa_tasks_schema.json` structure and v6.23.5 field baseline."""
    schema = _load_vendored_json("maa_tasks_schema.json")
    Draft7Validator.check_schema(schema)

    actual_fields = extract_definition_fields(schema)
    diff = diff_field_maps(VENDORED_MAA_TASKS_SCHEMA_FIELDS, actual_fields)
    assert not diff["has_drift"], (
        "Vendored maa_tasks_schema.json drifted from v6.23.5 baseline: "
        f"{json.dumps(diff, indent=2)}"
    )

    # Verify vendored maa-infra.schema.json is also a valid Draft-07 schema
    infra_schema = _load_vendored_json("maa-infra.schema.json")
    Draft7Validator.check_schema(infra_schema)
    assert "properties" in infra_schema


def test_registry_covers_all_20_task_types_and_on_disk_schemas() -> None:
    """Ensure `TaskRegistry` registers all 20 canonical task types with matching schema files."""
    registry = build_default_registry(strict=True)
    registered_types = list(registry.list_types())

    assert len(ALL_TASK_TYPES) == 20
    assert registered_types == list(ALL_TASK_TYPES)
    assert set(EXPECTED_TASK_FIELDS.keys()) == set(ALL_TASK_TYPES)

    on_disk_names = sorted(p.stem for p in TASK_SCHEMAS_DIR.glob("*.json"))
    assert set(on_disk_names) == set(ALL_TASK_TYPES), (
        f"On-disk task schemas mismatch ALL_TASK_TYPES: "
        f"extra={sorted(set(on_disk_names) - set(ALL_TASK_TYPES))}, "
        f"missing={sorted(set(ALL_TASK_TYPES) - set(on_disk_names))}"
    )


def test_all_20_task_schemas_match_expected_fields_and_mutability_contract() -> None:
    """Compare all 20 TaskRegistry schemas against MCP_SPEC.md §5.1 field & mutability contracts."""
    registry = build_default_registry(strict=True)
    actual_field_map: dict[str, frozenset[str]] = {}

    for task_type in ALL_TASK_TYPES:
        spec = registry.get(task_type)
        schema = spec.schema()

        # Draft 2020-12 schema compliance
        Draft202012Validator.check_schema(schema)
        assert schema.get("$id") == f"maa://schema/task/{task_type}"
        assert schema.get("type") == "object"
        assert schema.get("additionalProperties") is True

        props = schema.get("properties")
        assert isinstance(props, Mapping), f"{task_type} schema must define properties mapping"
        prop_names = frozenset(str(k) for k in props)
        actual_field_map[task_type] = prop_names

        # Common universal parameter & mutability completeness
        assert "enable" in prop_names, f"{task_type} schema missing universal 'enable' property"
        for field_name, prop_schema in props.items():
            assert isinstance(prop_schema, Mapping)
            is_ext = bool(prop_schema.get("x-maacp"))
            has_mut_flag = isinstance(prop_schema.get("runtime_mutable"), bool)
            assert is_ext or has_mut_flag, (
                f"{task_type}.{field_name} missing boolean 'runtime_mutable' annotation"
            )

        mutable_set = set(spec.runtime_mutable_fields)
        immutable_set = set(spec.immutable_fields)
        ext_set = set(spec.maacp_extensions)

        assert mutable_set.isdisjoint(immutable_set), (
            f"{task_type} has overlapping mutable/immutable fields: "
            f"{sorted(mutable_set & immutable_set)}"
        )
        assert mutable_set | immutable_set == set(prop_names), (
            f"{task_type} mutable+immutable partition does not cover all properties"
        )
        assert ext_set.issubset(immutable_set), (
            f"{task_type} MAACP extensions must always be immutable: "
            f"{sorted(ext_set - immutable_set)}"
        )
        assert ext_set == set(EXPECTED_MAACP_EXTENSIONS.get(task_type, frozenset())), (
            f"{task_type} MAACP extension fields changed: actual={sorted(ext_set)}"
        )

        # Verify every example passes schema validation
        examples = spec.examples()
        assert len(examples) >= 1, f"{task_type} must provide at least one example"
        for example in examples:
            spec.validate(example)

    diff = diff_field_maps(EXPECTED_TASK_FIELDS, actual_field_map)
    assert not diff["has_drift"], (
        f"TaskRegistry 20-task schema field drift detected:\n{json.dumps(diff, indent=2)}"
    )

    # Mandatory policy text must remain verbatim in Fight & Custom schemas
    fight_schema = registry.get("Fight").schema()
    assert POLICY_STONE_GACHA in fight_schema["description"]
    assert POLICY_STONE_GACHA in fight_schema["properties"]["stone"]["description"]

    custom_schema = registry.get("Custom").schema()
    assert POLICY_STONE_GACHA in custom_schema["description"]
    assert POLICY_STONE_GACHA in custom_schema["properties"]["task_names"]["description"]


def test_cross_check_vendored_schema_and_registry_task_overlap() -> None:
    """Cross-check any task defs shared between `maa_tasks_schema.json` and `TaskRegistry`."""
    vendored = _load_vendored_json("maa_tasks_schema.json")
    vendored_defs = extract_definition_fields(vendored)
    registry = build_default_registry(strict=True)

    # If upstream maa_tasks_schema.json ever adds high-level task defs matching ALL_TASK_TYPES,
    # ensure every non-extension property is covered by TaskRegistry.
    overlapping_types = set(vendored_defs.keys()) & set(ALL_TASK_TYPES)
    missing_by_task: dict[str, list[str]] = {}
    for task_type in sorted(overlapping_types):
        spec = registry.get(task_type)
        registry_core_fields = set(spec.schema().get("properties", {}).keys()) - set(
            spec.maacp_extensions
        )
        missing = sorted(vendored_defs[task_type] - registry_core_fields)
        if missing:
            missing_by_task[task_type] = missing

    assert not missing_by_task, (
        f"TaskRegistry missing fields present in maa_tasks_schema.json: {missing_by_task}"
    )


# ---------------------------------------------------------------------------
# Live upstream drift detection (nightly CI: `-m live_github`)
# ---------------------------------------------------------------------------


@pytest.mark.live_github
@pytest.mark.asyncio
async def test_upstream_maa_tasks_schema_drift() -> None:
    """Fetch latest stable MAA `docs/maa_tasks_schema.json` and detect schema field drift."""
    importlib.import_module("maacp.daemon.services")
    from maacp.core.install.github import MAA_CORE_REPO, GitHubClient

    vendored = _load_vendored_json("maa_tasks_schema.json")
    vendored_fields = extract_definition_fields(vendored)

    async with GitHubClient() as client:
        release = await client.get_latest_release(MAA_CORE_REPO, channel="stable")
        raw_bytes = await client.get_raw_file(
            MAA_CORE_REPO,
            release.tag,
            "docs/maa_tasks_schema.json",
        )
        raw_infra = await client.get_raw_file(
            MAA_CORE_REPO,
            release.tag,
            "docs/maa-infra.schema.json",
        )

    upstream = json.loads(raw_bytes.decode("utf-8"))
    assert isinstance(upstream, dict)
    Draft7Validator.check_schema(upstream)

    upstream_infra = json.loads(raw_infra.decode("utf-8"))
    assert isinstance(upstream_infra, dict)
    Draft7Validator.check_schema(upstream_infra)

    upstream_fields = extract_definition_fields(upstream)
    diff = diff_field_maps(vendored_fields, upstream_fields)
    assert not diff["has_drift"], (
        f"Upstream {MAA_CORE_REPO}@{release.tag} docs/maa_tasks_schema.json drifted from "
        f"vendored copy:\n{json.dumps(diff, indent=2, ensure_ascii=False)}"
    )

    # Also cross-check if upstream introduced definitions matching any of the 20 task types
    registry = build_default_registry(strict=True)
    uncovered: dict[str, list[str]] = {}
    for task_type in sorted(set(upstream_fields.keys()) & set(ALL_TASK_TYPES)):
        spec = registry.get(task_type)
        registry_core_fields = set(spec.schema().get("properties", {}).keys()) - set(
            spec.maacp_extensions
        )
        missing = sorted(upstream_fields[task_type] - registry_core_fields)
        if missing:
            uncovered[task_type] = missing

    assert not uncovered, (
        f"Upstream {MAA_CORE_REPO}@{release.tag} added task parameters not yet covered in "
        f"TaskRegistry: {json.dumps(uncovered, indent=2, ensure_ascii=False)}"
    )
