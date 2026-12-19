# SPDX-License-Identifier: AGPL-3.0-only
"""SSS (Stationary Security Service / 保全派驻) copilot validation (MCP_SPEC.md §7.2 rule 10)."""

from __future__ import annotations

from typing import Any

from maacp.copilot.whitelist import (
    MAX_ACTIONS,
    check_core_compatibility,
    filter_doc,
    filter_operator,
    is_int,
    validate_single_action,
)
from maacp.errors import WarningCode, WarningDict, make_warning

# Top-level whitelist for SSS copilot (MCP_SPEC.md §7.2 rule 10)
SSS_TOP_LEVEL_KEYS: frozenset[str] = frozenset(
    {
        "type",
        "stage_name",
        "opers",
        "tool_men",
        "equipment",
        "strategy",
        "buff",
        "drops",
        "blacklist",
        "stages",
        "minimum_required",
        "doc",
    }
)

# Per-stage whitelist in `stages[]`
SSS_STAGE_KEYS: frozenset[str] = frozenset(
    {
        "stage_name",
        "strategies",
        "draw_as_possible",
        "actions",
    }
)


def validate_sss_copilot(
    data: dict[str, Any],
    *,
    installed_core_version: str | None = None,
) -> tuple[dict[str, Any] | None, list[WarningDict], list[str], dict[str, int], bool]:
    """Validate and whitelist-filter an SSS copilot JSON object.

    Returns `(cleaned_or_none, warnings, reasons, stats, core_compatible)`.
    """
    warnings: list[WarningDict] = []
    reasons: list[str] = []

    cleaned: dict[str, Any] = {}
    for key, val in data.items():
        if key not in SSS_TOP_LEVEL_KEYS:
            warnings.append(
                make_warning(
                    WarningCode.FIELD_DROPPED,
                    f"Dropped non-whitelisted SSS top-level field '{key}'",
                )
            )
            continue
        cleaned[key] = val

    # type must be "SSS"
    raw_type = cleaned.get("type")
    if raw_type != "SSS":
        reasons.append(f"SSS copilot requires type='SSS' (got {raw_type!r})")

    # stage_name required
    stage_name = cleaned.get("stage_name")
    if not isinstance(stage_name, str) or not stage_name.strip():
        reasons.append("SSS copilot requires non-empty top-level stage_name")

    # optional minimum_required
    minimum_required = cleaned.get("minimum_required")
    if "minimum_required" in cleaned and (
        not isinstance(minimum_required, str) or not minimum_required.strip()
    ):
        reasons.append("minimum_required must be a non-empty string")

    # optional doc
    if "doc" in cleaned:
        filtered_doc = filter_doc(cleaned["doc"], warnings, reasons)
        if filtered_doc is not None:
            cleaned["doc"] = filtered_doc

    # optional opers
    cleaned_opers: list[dict[str, Any]] = []
    if "opers" in cleaned:
        raw_opers = cleaned["opers"]
        if not isinstance(raw_opers, list):
            reasons.append("opers must be a list")
        else:
            for idx, raw_op in enumerate(raw_opers):
                op = filter_operator(raw_op, warnings, reasons, path=f"opers[{idx}]")
                if op is not None:
                    cleaned_opers.append(op)
            cleaned["opers"] = cleaned_opers

    # optional tool_men: {role: count}
    if "tool_men" in cleaned:
        raw_tm = cleaned["tool_men"]
        if not isinstance(raw_tm, dict):
            reasons.append("tool_men must be an object mapping role -> count")
        else:
            for role_key, count_val in raw_tm.items():
                if not isinstance(role_key, str) or not is_int(count_val) or count_val < 0:
                    reasons.append(f"tool_men.{role_key} must be an integer >= 0")

    # optional list-of-string fields
    for list_field in ("equipment", "blacklist"):
        if list_field in cleaned:
            raw_list = cleaned[list_field]
            if not isinstance(raw_list, list) or not all(isinstance(x, str) for x in raw_list):
                reasons.append(f"{list_field} must be a list of strings")

    # optional drops
    if "drops" in cleaned and not isinstance(cleaned["drops"], list):
        reasons.append("drops must be a list")

    # optional string fields
    for str_field in ("strategy", "buff"):
        if str_field in cleaned and not isinstance(cleaned[str_field], str):
            reasons.append(f"{str_field} must be a string")

    # stages[] required and non-empty
    total_actions = 0
    cleaned_stages: list[dict[str, Any]] = []
    if "stages" not in cleaned:
        reasons.append("SSS copilot requires non-empty stages list")
    elif not isinstance(cleaned["stages"], list) or len(cleaned["stages"]) == 0:
        reasons.append("stages must be a non-empty list")
    else:
        for s_idx, raw_stage in enumerate(cleaned["stages"]):
            spath = f"stages[{s_idx}]"
            if not isinstance(raw_stage, dict):
                reasons.append(f"{spath} must be an object")
                continue
            cleaned_stage: dict[str, Any] = {}
            for skey, sval in raw_stage.items():
                if skey not in SSS_STAGE_KEYS:
                    warnings.append(
                        make_warning(
                            WarningCode.FIELD_DROPPED,
                            f"Dropped non-whitelisted field {spath}.{skey}",
                        )
                    )
                    continue
                cleaned_stage[skey] = sval

            st_name = cleaned_stage.get("stage_name")
            if not isinstance(st_name, str) or not st_name.strip():
                reasons.append(f"{spath}.stage_name must be a non-empty string")

            if "draw_as_possible" in cleaned_stage and not isinstance(
                cleaned_stage["draw_as_possible"], bool
            ):
                reasons.append(f"{spath}.draw_as_possible must be a boolean")

            if "strategies" in cleaned_stage and not isinstance(
                cleaned_stage["strategies"], list
            ):
                reasons.append(f"{spath}.strategies must be a list")

            if "actions" in cleaned_stage:
                raw_actions = cleaned_stage["actions"]
                if not isinstance(raw_actions, list):
                    reasons.append(f"{spath}.actions must be a list")
                else:
                    total_actions += len(raw_actions)
                    if total_actions > MAX_ACTIONS:
                        reasons.append(
                            f"Total SSS actions count {total_actions} exceeds maximum {MAX_ACTIONS}"
                        )
                    else:
                        stage_actions: list[dict[str, Any]] = []
                        for a_idx, raw_act in enumerate(raw_actions):
                            act_cleaned, act_warns, act_reasons = validate_single_action(
                                raw_act, path=f"{spath}.actions[{a_idx}]"
                            )
                            warnings.extend(act_warns)
                            reasons.extend(act_reasons)
                            if act_cleaned is not None:
                                stage_actions.append(act_cleaned)
                        cleaned_stage["actions"] = stage_actions

            cleaned_stages.append(cleaned_stage)
        cleaned["stages"] = cleaned_stages

    core_compatible = check_core_compatibility(
        minimum_required if isinstance(minimum_required, str) else None,
        installed_core_version,
        warnings,
    )

    stats = {
        "opers": len(cleaned_opers),
        "groups": 0,
        "actions": total_actions,
    }
    return (cleaned if not reasons else None), warnings, reasons, stats, core_compatible


__all__ = [
    "SSS_STAGE_KEYS",
    "SSS_TOP_LEVEL_KEYS",
    "validate_sss_copilot",
]
