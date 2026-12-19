# SPDX-License-Identifier: AGPL-3.0-only
"""Pure MAA official Copilot field and action-type whitelist validation.

Strictly aligned with MCP_SPEC.md §7.2 (no separate keyword blacklist; all
non-whitelisted fields are stripped with `FIELD_DROPPED` warnings).
"""

from __future__ import annotations

import math
import re
from typing import Any

from maacp.errors import WarningCode, WarningDict, make_warning

# Size & structural limits (MCP_SPEC.md §7.2 rule 1)
MAX_JSON_BYTES = 2 * 1024 * 1024  # 2 MB
MAX_ACTIONS = 3000
MAX_STRING_LENGTH = 2000
MAX_NESTING_DEPTH = 8

# Frame bounds for rect / begin / end
CORE_FRAME_WIDTH = 1280
CORE_FRAME_HEIGHT = 720
MAX_MAP_COORD = 30
MAX_CAMERA_DISTANCE = 20.0
MAX_DELAY_MS = 600_000
SPECIAL_TIMEOUT_VALUES: frozenset[int] = frozenset({-1, 999_999_999})

# Top-level whitelist for copilot / paradox (MCP_SPEC.md §7.2 rule 3)
TOP_LEVEL_KEYS: frozenset[str] = frozenset(
    {
        "version",
        "stage_name",
        "difficulty",
        "minimum_required",
        "doc",
        "opers",
        "groups",
        "actions",
    }
)
REQUIRED_TOP_LEVEL_KEYS: tuple[str, ...] = ("stage_name", "minimum_required", "actions")

# doc object whitelist
DOC_KEYS: frozenset[str] = frozenset({"title", "details", "title_color", "details_color"})

# Operator & requirements whitelists (MCP_SPEC.md §7.2 rule 4)
OPER_KEYS: frozenset[str] = frozenset(
    {
        "name",
        "role",
        "skill",
        "skill_usage",
        "skill_times",
        "requirements",
    }
)
REQUIREMENT_KEYS: frozenset[str] = frozenset(
    {
        "elite",
        "level",
        "skill_level",
        "module",
        "module_level",
        "potential",
    }
)
GROUP_KEYS: frozenset[str] = frozenset({"name", "opers"})

# Action type whitelist: 13 canonical types, English (case-insensitive) + Chinese aliases
# (MCP_SPEC.md §7.2 rule 5)
CANONICAL_ACTION_TYPES: tuple[str, ...] = (
    "Deploy",
    "Skill",
    "Retreat",
    "SpeedUp",
    "BulletTime",
    "SkillUsage",
    "Output",
    "SkillDaemon",
    "MoveCamera",
    "ResetStopwatch",
    "Click",
    "Swipe",
    "SetUnitLocation",
)

ACTION_TYPE_ALIASES: dict[str, str] = {
    "deploy": "Deploy",
    "部署": "Deploy",
    "skill": "Skill",
    "技能": "Skill",
    "retreat": "Retreat",
    "撤退": "Retreat",
    "speedup": "SpeedUp",
    "二倍速": "SpeedUp",
    "bullettime": "BulletTime",
    "子弹时间": "BulletTime",
    "skillusage": "SkillUsage",
    "技能用法": "SkillUsage",
    "output": "Output",
    "打印": "Output",
    "skilldaemon": "SkillDaemon",
    "摆完挂机": "SkillDaemon",
    "movecamera": "MoveCamera",
    "移动镜头": "MoveCamera",
    "resetstopwatch": "ResetStopwatch",
    "重置全局计时器": "ResetStopwatch",
    "click": "Click",
    "点击": "Click",
    "swipe": "Swipe",
    "滑动": "Swipe",
    "setunitlocation": "SetUnitLocation",
    "设置单位坐标": "SetUnitLocation",
}

# Action field whitelist (MCP_SPEC.md §7.2 rule 6)
ACTION_KEYS: frozenset[str] = frozenset(
    {
        "type",
        "kills",
        "costs",
        "cost_changes",
        "cooling",
        "elapsed_time",
        "time_elapsed",
        "name",
        "role",
        "location",
        "rect",
        "direction",
        "skill_usage",
        "skill_times",
        "skip_if_not_ready",
        "pre_delay",
        "post_delay",
        "timeout",
        "distance",
        "keep_kills",
        "begin",
        "end",
        "duration",
        "extra_swipe",
        "slope_in",
        "slope_out",
        "with_pause",
        "high_resolution_swipe_fix",
        "doc",
        "doc_color",
    }
)

# Direction whitelist (MCP_SPEC.md §7.2 rule 7)
DIRECTION_VALUES: frozenset[str] = frozenset(
    {"left", "right", "up", "down", "none", "左", "右", "上", "下", "无"}
)

_SEMVER_RE = re.compile(
    r"^[vV]?(\d+)\.(\d+)(?:\.(\d+))?(?:-([0-9A-Za-z.-]+))?(?:\+[0-9A-Za-z.-]+)?$"
)


def is_int(value: Any) -> bool:
    """Return True if `value` is an exact `int` (excluding `bool`)."""
    return isinstance(value, int) and not isinstance(value, bool)


def is_number(value: Any) -> bool:
    """Return True if `value` is a finite `int` or `float` (excluding `bool`)."""
    if isinstance(value, bool):
        return False
    if isinstance(value, int):
        return True
    if isinstance(value, float):
        return math.isfinite(value)
    return False


def resolve_action_type(raw_type: Any) -> str | None:
    """Resolve an action `type` string to its canonical MAA action name.

    If `raw_type` is None (omitted), defaults to `"Deploy"` per MCP_SPEC.md §7.2 rule 5.
    Returns None if `raw_type` is not in the 13-type whitelist.
    """
    if raw_type is None:
        return "Deploy"
    if not isinstance(raw_type, str):
        return None
    clean = raw_type.strip()
    if not clean:
        return None
    return ACTION_TYPE_ALIASES.get(clean.casefold())


def check_structure_limits(
    obj: Any,
    *,
    max_depth: int = MAX_NESTING_DEPTH,
    max_string_length: int = MAX_STRING_LENGTH,
) -> list[str]:
    """Check recursive nesting depth and string lengths across a JSON value."""
    reasons: list[str] = []
    depth_exceeded = False
    str_violations = 0

    def _walk(value: Any, depth: int, path: str) -> None:
        nonlocal depth_exceeded, str_violations
        if depth > max_depth:
            if not depth_exceeded:
                depth_exceeded = True
                reasons.append(f"JSON nesting depth exceeds limit {max_depth} at {path}")
            return
        if isinstance(value, str):
            if len(value) > max_string_length:
                str_violations += 1
                if str_violations <= 5:
                    reasons.append(
                        f"String at {path} length {len(value)} exceeds limit {max_string_length}"
                    )
        elif isinstance(value, dict):
            for k, v in value.items():
                if isinstance(k, str) and len(k) > max_string_length:
                    str_violations += 1
                    if str_violations <= 5:
                        reasons.append(
                            f"Key at {path} length {len(k)} exceeds limit {max_string_length}"
                        )
                _walk(v, depth + 1, f"{path}.{k}")
        elif isinstance(value, list):
            for idx, item in enumerate(value):
                _walk(item, depth + 1, f"{path}[{idx}]")

    _walk(obj, 0, "$")
    return reasons


def filter_doc(
    raw_doc: Any,
    warnings: list[WarningDict],
    reasons: list[str],
    *,
    path: str = "doc",
) -> dict[str, Any] | None:
    """Validate and whitelist-filter a `doc` metadata object."""
    if raw_doc is None:
        return None
    if not isinstance(raw_doc, dict):
        reasons.append(f"{path} must be an object")
        return None
    cleaned: dict[str, Any] = {}
    for key, val in raw_doc.items():
        if key not in DOC_KEYS:
            warnings.append(
                make_warning(
                    WarningCode.FIELD_DROPPED,
                    f"Dropped non-whitelisted field {path}.{key}",
                )
            )
            continue
        if not isinstance(val, str):
            reasons.append(f"{path}.{key} must be a string")
            continue
        cleaned[key] = val
    return cleaned


def filter_requirements(
    raw_req: Any,
    warnings: list[WarningDict],
    reasons: list[str],
    *,
    path: str,
) -> dict[str, Any] | None:
    """Validate and whitelist-filter an operator `requirements` dict (v3 ranges)."""
    if raw_req is None:
        return None
    if not isinstance(raw_req, dict):
        reasons.append(f"{path} must be an object")
        return None

    cleaned: dict[str, Any] = {}
    bounds: dict[str, tuple[int, int]] = {
        "elite": (-1, 2),
        "level": (-1, 90),
        "skill_level": (-1, 10),
        "module": (-1, 5),
        "module_level": (-1, 3),
        "potential": (-1, 6),
    }

    for key, val in raw_req.items():
        if key not in REQUIREMENT_KEYS:
            warnings.append(
                make_warning(
                    WarningCode.FIELD_DROPPED,
                    f"Dropped non-whitelisted field {path}.{key}",
                )
            )
            continue
        if not is_int(val):
            reasons.append(f"{path}.{key} must be an integer")
            continue
        lo, hi = bounds[key]
        if not (lo <= val <= hi):
            reasons.append(f"{path}.{key}={val} out of allowed range [{lo}, {hi}]")
            continue
        cleaned[key] = val
    return cleaned


def filter_operator(
    raw_oper: Any,
    warnings: list[WarningDict],
    reasons: list[str],
    *,
    path: str,
) -> dict[str, Any] | None:
    """Validate and whitelist-filter a single operator entry (MCP_SPEC.md §7.2 rule 4)."""
    if not isinstance(raw_oper, dict):
        reasons.append(f"{path} must be an object")
        return None

    cleaned: dict[str, Any] = {}
    for key, val in raw_oper.items():
        if key not in OPER_KEYS:
            warnings.append(
                make_warning(
                    WarningCode.FIELD_DROPPED,
                    f"Dropped non-whitelisted field {path}.{key}",
                )
            )
            continue
        if key == "name":
            if not isinstance(val, str) or not val.strip():
                reasons.append(f"{path}.name must be a non-empty string")
            else:
                cleaned["name"] = val
        elif key == "role":
            if not isinstance(val, str):
                reasons.append(f"{path}.role must be a string")
            else:
                cleaned["role"] = val
        elif key == "skill":
            if not is_int(val) or not (0 <= val <= 3):
                reasons.append(f"{path}.skill must be an integer in 0..3")
            else:
                cleaned["skill"] = val
        elif key == "skill_usage":
            if not is_int(val) or not (0 <= val <= 3):
                reasons.append(f"{path}.skill_usage must be an integer in 0..3")
            else:
                cleaned["skill_usage"] = val
        elif key == "skill_times":
            if not is_int(val) or val < 0:
                reasons.append(f"{path}.skill_times must be an integer >= 0")
            else:
                cleaned["skill_times"] = val
        elif key == "requirements":
            req = filter_requirements(val, warnings, reasons, path=f"{path}.requirements")
            if req is not None:
                cleaned["requirements"] = req

    if "name" not in cleaned and "name" not in raw_oper:
        reasons.append(f"{path}.name is required")

    return cleaned


def filter_groups(
    raw_groups: Any,
    warnings: list[WarningDict],
    reasons: list[str],
) -> list[dict[str, Any]]:
    """Validate and whitelist-filter `groups[]`."""
    if raw_groups is None:
        return []
    if not isinstance(raw_groups, list):
        reasons.append("groups must be a list")
        return []

    cleaned_groups: list[dict[str, Any]] = []
    for idx, raw_group in enumerate(raw_groups):
        gpath = f"groups[{idx}]"
        if not isinstance(raw_group, dict):
            reasons.append(f"{gpath} must be an object")
            continue
        cleaned_group: dict[str, Any] = {}
        for key, val in raw_group.items():
            if key not in GROUP_KEYS:
                warnings.append(
                    make_warning(
                        WarningCode.FIELD_DROPPED,
                        f"Dropped non-whitelisted field {gpath}.{key}",
                    )
                )
                continue
            if key == "name":
                if not isinstance(val, str) or not val.strip():
                    reasons.append(f"{gpath}.name must be a non-empty string")
                else:
                    cleaned_group["name"] = val
            elif key == "opers":
                if not isinstance(val, list):
                    reasons.append(f"{gpath}.opers must be a list")
                else:
                    g_opers: list[Any] = []
                    for oidx, item in enumerate(val):
                        op = filter_operator(
                            item, warnings, reasons, path=f"{gpath}.opers[{oidx}]"
                        )
                        if op is not None:
                            g_opers.append(op)
                    cleaned_group["opers"] = g_opers
        if "name" not in cleaned_group and "name" not in raw_group:
            reasons.append(f"{gpath}.name is required")
        cleaned_groups.append(cleaned_group)
    return cleaned_groups


def _validate_location(val: Any, path: str, reasons: list[str]) -> bool:
    if not isinstance(val, list) or len(val) != 2:
        reasons.append(f"{path} must be a 2-element integer array [x, y]")
        return False
    x, y = val
    if not (is_int(x) and is_int(y)):
        reasons.append(f"{path} elements must be integers")
        return False
    if not (0 <= x <= MAX_MAP_COORD and 0 <= y <= MAX_MAP_COORD):
        reasons.append(f"{path}={val} out of allowed map bounds 0..{MAX_MAP_COORD}")
        return False
    return True


def _validate_rect(val: Any, path: str, reasons: list[str]) -> bool:
    if not isinstance(val, list) or len(val) != 4:
        reasons.append(f"{path} must be a 4-element integer array [x, y, w, h]")
        return False
    x, y, w, h = val
    if not all(is_int(c) for c in (x, y, w, h)):
        reasons.append(f"{path} elements must be integers")
        return False
    if (
        x < 0
        or y < 0
        or w < 0
        or h < 0
        or x > CORE_FRAME_WIDTH
        or y > CORE_FRAME_HEIGHT
        or x + w > CORE_FRAME_WIDTH
        or y + h > CORE_FRAME_HEIGHT
    ):
        reasons.append(
            f"{path}={val} falls outside {CORE_FRAME_WIDTH}x{CORE_FRAME_HEIGHT} frame bounds"
        )
        return False
    return True


def _validate_distance(val: Any, path: str, reasons: list[str]) -> bool:
    if not isinstance(val, list) or len(val) != 2:
        reasons.append(f"{path} must be a 2-element numeric array [dx, dy]")
        return False
    dx, dy = val
    if not (is_number(dx) and is_number(dy)):
        reasons.append(f"{path} elements must be finite numbers")
        return False
    if abs(dx) > MAX_CAMERA_DISTANCE or abs(dy) > MAX_CAMERA_DISTANCE:
        reasons.append(f"{path}={val} exceeds allowed magnitude |v| <= {MAX_CAMERA_DISTANCE:g}")
        return False
    return True


def _validate_direction(val: Any, path: str, reasons: list[str]) -> bool:
    if not isinstance(val, str) or val.strip().casefold() not in DIRECTION_VALUES:
        reasons.append(
            f"{path}={val!r} must be one of Left|Right|Up|Down|None|左|右|上|下|无"
        )
        return False
    return True


def _validate_delay(val: Any, path: str, reasons: list[str], *, is_timeout: bool = False) -> bool:
    if not is_number(val):
        reasons.append(f"{path} must be a finite number")
        return False
    if is_timeout and is_int(val) and val in SPECIAL_TIMEOUT_VALUES:
        return True
    if val < 0 or val > MAX_DELAY_MS:
        reasons.append(f"{path}={val} out of allowed range 0..{MAX_DELAY_MS} ms")
        return False
    return True


def validate_single_action(
    raw_action: Any,
    *,
    path: str = "action",
) -> tuple[dict[str, Any] | None, list[WarningDict], list[str]]:
    """Validate and whitelist-filter a single MAA combat action (MCP_SPEC.md §7.2 rules 5–7).

    Returns `(cleaned_action_or_none, warnings, reasons)`. Reusable by `SingleStep(action)`.
    """
    warnings: list[WarningDict] = []
    reasons: list[str] = []

    if not isinstance(raw_action, dict):
        reasons.append(f"{path} must be an object")
        return None, warnings, reasons

    # Validate action type (omitted defaults to Deploy)
    raw_type = raw_action.get("type")
    canonical_type = resolve_action_type(raw_type)
    if canonical_type is None:
        reasons.append(f"{path}.type={raw_type!r} is not in the allowed action whitelist")
        return None, warnings, reasons

    cleaned: dict[str, Any] = {}
    for key, val in raw_action.items():
        if key not in ACTION_KEYS:
            warnings.append(
                make_warning(
                    WarningCode.FIELD_DROPPED,
                    f"Dropped non-whitelisted field {path}.{key}",
                )
            )
            continue

        field_path = f"{path}.{key}"
        if key == "type":
            cleaned["type"] = val
        elif key == "location":
            if _validate_location(val, field_path, reasons):
                cleaned["location"] = val
        elif key in {"rect", "begin", "end"}:
            if _validate_rect(val, field_path, reasons):
                cleaned[key] = val
        elif key == "direction":
            if _validate_direction(val, field_path, reasons):
                cleaned["direction"] = val
        elif key == "distance":
            if _validate_distance(val, field_path, reasons):
                cleaned["distance"] = val
        elif key in {"pre_delay", "post_delay", "duration", "elapsed_time", "time_elapsed"}:
            if _validate_delay(val, field_path, reasons, is_timeout=False):
                cleaned[key] = val
        elif key == "timeout":
            if _validate_delay(val, field_path, reasons, is_timeout=True):
                cleaned["timeout"] = val
        elif key == "skill_usage":
            if not is_int(val) or not (0 <= val <= 3):
                reasons.append(f"{field_path} must be an integer in 0..3")
            else:
                cleaned["skill_usage"] = val
        elif key in {"kills", "costs", "cooling", "skill_times"}:
            if not is_int(val) or val < 0:
                reasons.append(f"{field_path} must be an integer >= 0")
            else:
                cleaned[key] = val
        elif key == "cost_changes":
            if not is_int(val):
                reasons.append(f"{field_path} must be an integer")
            else:
                cleaned["cost_changes"] = val
        elif key in {
            "skip_if_not_ready",
            "keep_kills",
            "extra_swipe",
            "with_pause",
            "high_resolution_swipe_fix",
        }:
            if not isinstance(val, bool):
                reasons.append(f"{field_path} must be a boolean")
            else:
                cleaned[key] = val
        elif key in {"slope_in", "slope_out"}:
            if not is_number(val):
                reasons.append(f"{field_path} must be a finite number")
            else:
                cleaned[key] = val
        elif key in {"name", "role", "doc", "doc_color"}:
            if not isinstance(val, str):
                reasons.append(f"{field_path} must be a string")
            else:
                cleaned[key] = val

    # Required fields per canonical action type (MCP_SPEC.md §7.2 rule 7)
    if canonical_type == "Deploy":
        name_val = cleaned.get("name")
        if (not isinstance(name_val, str) or not name_val.strip()) and (
            "name" not in raw_action
            or (isinstance(raw_action.get("name"), str) and not raw_action["name"].strip())
        ):
            reasons.append(f"{path} (Deploy) requires non-empty name")
        if "location" not in raw_action:
            reasons.append(f"{path} (Deploy) requires location")
        if "direction" not in raw_action:
            reasons.append(f"{path} (Deploy) requires direction")
    elif canonical_type == "Click":
        if "rect" not in raw_action and "location" not in raw_action:
            reasons.append(f"{path} (Click) requires rect or location")
    elif canonical_type == "Swipe":
        if "begin" not in raw_action:
            reasons.append(f"{path} (Swipe) requires begin")
        if "end" not in raw_action:
            reasons.append(f"{path} (Swipe) requires end")
    elif canonical_type == "SetUnitLocation":
        name_val = cleaned.get("name")
        if (not isinstance(name_val, str) or not name_val.strip()) and (
            "name" not in raw_action
            or (isinstance(raw_action.get("name"), str) and not raw_action["name"].strip())
        ):
            reasons.append(f"{path} (SetUnitLocation) requires non-empty name")
        if "location" not in raw_action:
            reasons.append(f"{path} (SetUnitLocation) requires location")
    elif canonical_type == "MoveCamera" and "distance" not in raw_action:
        reasons.append(f"{path} (MoveCamera) requires distance")

    return (cleaned if not reasons else None), warnings, reasons


def parse_semver(version: str) -> tuple[int, int, int, int, str] | None:
    """Parse a semver string (e.g. `v6.23.5`, `v4.0.0-beta.1`) into a comparable tuple.

    Tuple layout: `(major, minor, patch, is_stable, prerelease)` where `is_stable` is
    `1` for final releases and `0` for prereleases so `v6.23.5-beta.1 < v6.23.5`.
    """
    m = _SEMVER_RE.match(version.strip())
    if not m:
        return None
    major = int(m.group(1))
    minor = int(m.group(2))
    patch = int(m.group(3) or 0)
    prerelease = m.group(4) or ""
    is_stable = 0 if prerelease else 1
    return (major, minor, patch, is_stable, prerelease)


def check_core_compatibility(
    minimum_required: str | None,
    installed_core_version: str | None,
    warnings: list[WarningDict],
) -> bool:
    """Check if `minimum_required` <= `installed_core_version` (MCP_SPEC.md §7.2 rule 9)."""
    if not minimum_required or not installed_core_version:
        return True
    req_ver = parse_semver(minimum_required)
    core_ver = parse_semver(installed_core_version)
    if req_ver is None or core_ver is None:
        return True
    if req_ver > core_ver:
        warnings.append(
            make_warning(
                WarningCode.CORE_INCOMPATIBLE,
                (
                    f"Copilot requires Core {minimum_required}, "
                    f"which is newer than installed Core {installed_core_version}"
                ),
            )
        )
        return False
    return True


def validate_standard_copilot_whitelist(
    data: dict[str, Any],
    *,
    installed_core_version: str | None = None,
) -> tuple[dict[str, Any] | None, list[WarningDict], list[str], dict[str, int], bool]:
    """Run pure-whitelist validation on a standard `copilot` or `paradox` JSON object.

    Returns `(cleaned_or_none, warnings, reasons, stats, core_compatible)`.
    """
    warnings: list[WarningDict] = []
    reasons: list[str] = []

    # Rule 3: top-level key whitelist
    cleaned: dict[str, Any] = {}
    for key, val in data.items():
        if key not in TOP_LEVEL_KEYS:
            warnings.append(
                make_warning(
                    WarningCode.FIELD_DROPPED,
                    f"Dropped non-whitelisted top-level field '{key}'",
                )
            )
            continue
        cleaned[key] = val

    # Check required top-level keys
    for req_key in REQUIRED_TOP_LEVEL_KEYS:
        if req_key not in cleaned:
            reasons.append(f"Missing required top-level field '{req_key}'")

    # Validate scalar top-level fields
    stage_name = cleaned.get("stage_name")
    if "stage_name" in cleaned and (not isinstance(stage_name, str) or not stage_name.strip()):
        reasons.append("stage_name must be a non-empty string")

    minimum_required = cleaned.get("minimum_required")
    if "minimum_required" in cleaned and (
        not isinstance(minimum_required, str) or not minimum_required.strip()
    ):
        reasons.append("minimum_required must be a non-empty string")

    if "version" in cleaned and not is_int(cleaned["version"]):
        reasons.append("version must be an integer")

    if "difficulty" in cleaned and (
        not is_int(cleaned["difficulty"]) or cleaned["difficulty"] < 0
    ):
        reasons.append("difficulty must be an integer >= 0")

    # doc
    if "doc" in cleaned:
        filtered_doc = filter_doc(cleaned["doc"], warnings, reasons)
        if filtered_doc is not None:
            cleaned["doc"] = filtered_doc

    # Rule 4: opers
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

    # groups
    cleaned_groups: list[dict[str, Any]] = []
    if "groups" in cleaned:
        cleaned_groups = filter_groups(cleaned["groups"], warnings, reasons)
        cleaned["groups"] = cleaned_groups

    # Rules 5–7: actions
    cleaned_actions: list[dict[str, Any]] = []
    declared_names: set[str] = {
        op["name"] for op in cleaned_opers if isinstance(op.get("name"), str)
    } | {g["name"] for g in cleaned_groups if isinstance(g.get("name"), str)}

    if "actions" in cleaned:
        raw_actions = cleaned["actions"]
        if not isinstance(raw_actions, list):
            reasons.append("actions must be a list")
        else:
            if len(raw_actions) > MAX_ACTIONS:
                reasons.append(
                    f"actions count {len(raw_actions)} exceeds maximum {MAX_ACTIONS}"
                )
            else:
                undeclared_reported: set[str] = set()
                for idx, raw_act in enumerate(raw_actions):
                    act_cleaned, act_warns, act_reasons = validate_single_action(
                        raw_act, path=f"actions[{idx}]"
                    )
                    warnings.extend(act_warns)
                    reasons.extend(act_reasons)
                    if act_cleaned is not None:
                        cleaned_actions.append(act_cleaned)
                        # Rule 8: reference consistency (Deploy.name in opers or groups)
                        canonical = resolve_action_type(act_cleaned.get("type"))
                        if canonical == "Deploy":
                            op_name = act_cleaned.get("name")
                            if (
                                isinstance(op_name, str)
                                and op_name not in declared_names
                                and op_name not in undeclared_reported
                            ):
                                undeclared_reported.add(op_name)
                                warnings.append(
                                    make_warning(
                                        WarningCode.UNDECLARED_OPERATOR,
                                        (
                                            f"Deploy action references '{op_name}' which is not "
                                            "declared in opers[] or groups[]"
                                        ),
                                    )
                                )
                cleaned["actions"] = cleaned_actions

    # Rule 9: Core version compatibility
    core_compatible = check_core_compatibility(
        minimum_required if isinstance(minimum_required, str) else None,
        installed_core_version,
        warnings,
    )

    stats = {
        "opers": len(cleaned_opers),
        "groups": len(cleaned_groups),
        "actions": len(cleaned_actions)
        if not isinstance(data.get("actions"), list) or len(data["actions"]) <= MAX_ACTIONS
        else len(data["actions"]),
    }
    return (cleaned if not reasons else None), warnings, reasons, stats, core_compatible


__all__ = [
    "ACTION_KEYS",
    "ACTION_TYPE_ALIASES",
    "CANONICAL_ACTION_TYPES",
    "CORE_FRAME_HEIGHT",
    "CORE_FRAME_WIDTH",
    "DIRECTION_VALUES",
    "DOC_KEYS",
    "GROUP_KEYS",
    "MAX_ACTIONS",
    "MAX_CAMERA_DISTANCE",
    "MAX_DELAY_MS",
    "MAX_JSON_BYTES",
    "MAX_MAP_COORD",
    "MAX_NESTING_DEPTH",
    "MAX_STRING_LENGTH",
    "OPER_KEYS",
    "REQUIRED_TOP_LEVEL_KEYS",
    "REQUIREMENT_KEYS",
    "SPECIAL_TIMEOUT_VALUES",
    "TOP_LEVEL_KEYS",
    "check_core_compatibility",
    "check_structure_limits",
    "filter_doc",
    "filter_groups",
    "filter_operator",
    "filter_requirements",
    "is_int",
    "is_number",
    "parse_semver",
    "resolve_action_type",
    "validate_single_action",
    "validate_standard_copilot_whitelist",
]
