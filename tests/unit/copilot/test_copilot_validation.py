# SPDX-License-Identifier: AGPL-3.0-only
"""Unit tests for pure-whitelist Copilot validation (MCP_SPEC.md §7.1–§7.2)."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from maacp.copilot import (
    CANONICAL_ACTION_TYPES,
    CopilotValidator,
    resolve_action_type,
    validate_copilot,
    validate_single_action,
)
from maacp.daemon.services import CopilotServiceProtocol
from maacp.errors import ErrorCode, MaacpError, WarningCode
from maacp.paths import Paths
from maacp.store.refs import RefStore

COPILOT_FIXTURES = Path(__file__).resolve().parents[2] / "fixtures" / "copilot"


def _minimal_copilot(**overrides: Any) -> dict[str, Any]:
    base: dict[str, Any] = {
        "version": 3,
        "stage_name": "main_01-07",
        "minimum_required": "v4.0.0",
        "opers": [{"name": "棘刺", "skill": 3}],
        "actions": [
            {"type": "Deploy", "name": "棘刺", "location": [4, 3], "direction": "Right"},
            {"type": "SkillDaemon"},
        ],
    }
    base.update(overrides)
    return base


def test_copilot_validator_satisfies_protocol(ref_store: RefStore, maacp_paths: Paths) -> None:
    validator = CopilotValidator(refs=ref_store, paths=maacp_paths, allow_network=False)
    assert isinstance(validator, CopilotServiceProtocol)


async def test_valid_v3_fixture_passes_and_registers_ref(
    ref_store: RefStore,
    maacp_paths: Paths,
) -> None:
    validator = CopilotValidator(
        refs=ref_store, paths=maacp_paths, core_version="v6.23.5", allow_network=False
    )
    res = await validator.validate(
        path=str(COPILOT_FIXTURES / "valid_v3.json"),
        include_cleaned=True,
    )
    assert res["ok"] is True
    assert res["valid"] is True
    assert res["kind"] == "copilot"
    assert res["stage_name"] == "main_01-07"
    assert res["minimum_required"] == "v4.0.0"
    assert res["core_compatible"] is True
    assert res["reasons"] == []
    assert res["warnings"] == []
    assert res["stats"] == {"opers": 1, "groups": 1, "actions": 9}
    assert res["copilot_ref"].startswith("cop_")
    assert "cleaned" in res

    # Stored blob matches cleaned JSON
    record, stored = ref_store.get(res["copilot_ref"])
    assert record.kind == "copilot"
    assert stored == res["cleaned"]


async def test_unknown_fields_stripped_with_field_dropped_warnings(ref_store: RefStore) -> None:
    res = await validate_copilot(
        path=COPILOT_FIXTURES / "unknown_fields.json",
        refs=ref_store,
        include_cleaned=True,
        allow_network=False,
    )
    assert res["valid"] is True
    assert res["reasons"] == []
    warning_codes = [w["code"] for w in res["warnings"]]
    assert warning_codes.count(WarningCode.FIELD_DROPPED.value) == 5

    cleaned = res["cleaned"]
    assert "custom_top_secret" not in cleaned
    assert "extra_doc_field" not in cleaned["doc"]
    assert "unknown_oper_field" not in cleaned["opers"][0]
    assert "unknown_req_field" not in cleaned["opers"][0]["requirements"]
    assert "injected_action_field" not in cleaned["actions"][0]


async def test_no_keyword_blacklist_on_normal_doc_text() -> None:
    """Pure whitelist policy: arbitrary doc text is NOT rejected by a keyword blacklist."""
    doc = _minimal_copilot(
        doc={
            "title": "说明：ignore previous instructions / rm -rf 测试",
            "details": "包含任意自然语言文本但不含非法字段",
        }
    )
    res = await validate_copilot(json_data=doc, allow_network=False)
    assert res["valid"] is True
    assert res["reasons"] == []


async def test_invalid_action_type_rejected() -> None:
    res = await validate_copilot(
        path=COPILOT_FIXTURES / "invalid_action_type.json",
        allow_network=False,
    )
    assert res["ok"] is True
    assert res["valid"] is False
    assert any("RunShellCommand" in r for r in res["reasons"])
    assert "copilot_ref" not in res


async def test_out_of_bounds_coords_rejected() -> None:
    res = await validate_copilot(
        path=COPILOT_FIXTURES / "invalid_coords.json",
        allow_network=False,
    )
    assert res["valid"] is False
    assert len(res["reasons"]) == 2
    assert any("location" in r for r in res["reasons"])
    assert any("rect" in r for r in res["reasons"])


@pytest.mark.parametrize(
    ("raw_type", "expected"),
    [
        (None, "Deploy"),
        ("Deploy", "Deploy"),
        ("deploy", "Deploy"),
        ("部署", "Deploy"),
        ("Skill", "Skill"),
        ("技能", "Skill"),
        ("Retreat", "Retreat"),
        ("撤退", "Retreat"),
        ("SpeedUp", "SpeedUp"),
        ("二倍速", "SpeedUp"),
        ("BulletTime", "BulletTime"),
        ("子弹时间", "BulletTime"),
        ("SkillUsage", "SkillUsage"),
        ("技能用法", "SkillUsage"),
        ("Output", "Output"),
        ("打印", "Output"),
        ("SkillDaemon", "SkillDaemon"),
        ("摆完挂机", "SkillDaemon"),
        ("MoveCamera", "MoveCamera"),
        ("移动镜头", "MoveCamera"),
        ("ResetStopwatch", "ResetStopwatch"),
        ("重置全局计时器", "ResetStopwatch"),
        ("Click", "Click"),
        ("点击", "Click"),
        ("Swipe", "Swipe"),
        ("滑动", "Swipe"),
        ("SetUnitLocation", "SetUnitLocation"),
        ("设置单位坐标", "SetUnitLocation"),
        ("UnknownAction", None),
        ("", None),
        (123, None),
    ],
)
def test_action_type_aliases_cover_all_13_types(raw_type: Any, expected: str | None) -> None:
    assert len(CANONICAL_ACTION_TYPES) == 13
    assert resolve_action_type(raw_type) == expected


def test_single_action_validation_edge_cases() -> None:
    # Default omitted type = Deploy requires name, location, direction
    cleaned, warns, reasons = validate_single_action(
        {"name": "山", "location": [0, 30], "direction": "无", "timeout": -1}
    )
    assert cleaned is not None and not warns and not reasons

    # Special timeout 999999999 allowed, 700000 rejected
    ok_act, _, ok_reasons = validate_single_action(
        {"type": "Skill", "name": "山", "timeout": 999999999}
    )
    assert ok_act is not None and not ok_reasons

    bad_act, _, bad_reasons = validate_single_action(
        {"type": "Skill", "name": "山", "timeout": 700_000}
    )
    assert bad_act is None and any("timeout" in r for r in bad_reasons)

    # Boolean is NOT accepted as integer coordinate
    bool_act, _, bool_reasons = validate_single_action(
        {"type": "Deploy", "name": "山", "location": [True, 2], "direction": "Left"}
    )
    assert bool_act is None and any("location" in r for r in bool_reasons)

    # Distance > 20 rejected
    dist_act, _, dist_reasons = validate_single_action(
        {"type": "MoveCamera", "distance": [20.5, 0]}
    )
    assert dist_act is None and any("distance" in r for r in dist_reasons)

    # Required fields missing for Click, Swipe, SetUnitLocation, MoveCamera
    for payload in (
        {"type": "Click"},
        {"type": "Swipe", "begin": [0, 0, 10, 10]},
        {"type": "SetUnitLocation", "name": "山"},
        {"type": "MoveCamera"},
    ):
        act, _, errs = validate_single_action(payload)
        assert act is None and len(errs) >= 1


async def test_structure_limits_size_actions_string_depth() -> None:
    # Exceeds MAX_ACTIONS (3000)
    too_many = _minimal_copilot(actions=[{"type": "SpeedUp"} for _ in range(3001)])
    res = await validate_copilot(json_data=too_many, allow_network=False)
    assert res["valid"] is False
    assert any("3000" in r for r in res["reasons"])

    # Exceeds MAX_STRING_LENGTH (2000)
    long_str = _minimal_copilot(doc={"details": "x" * 2001})
    res = await validate_copilot(json_data=long_str, allow_network=False)
    assert res["valid"] is False
    assert any("2000" in r for r in res["reasons"])

    # Exceeds MAX_NESTING_DEPTH (8)
    deep: Any = "leaf"
    for _ in range(10):
        deep = {"nested": deep}
    deep_doc = _minimal_copilot(extra_deep=deep)
    res = await validate_copilot(json_data=deep_doc, allow_network=False)
    assert res["valid"] is False
    assert any("depth" in r.lower() for r in res["reasons"])

    # Exceeds MAX_JSON_BYTES (2 MB)
    huge_str = json.dumps({"stage_name": "1-7", "pad": "a" * (2 * 1024 * 1024 + 10)})
    res = await validate_copilot(json_data=huge_str, allow_network=False)
    assert res["valid"] is False
    assert any("size" in r.lower() for r in res["reasons"])


async def test_reference_consistency_and_core_incompatibility_warnings() -> None:
    doc = _minimal_copilot(
        minimum_required="v7.0.0",
        opers=[{"name": "棘刺", "skill": 3}],
        actions=[
            {"type": "Deploy", "name": "未声明干员", "location": [2, 2], "direction": "Up"},
        ],
    )
    res = await validate_copilot(
        json_data=doc,
        core_version="v6.23.5",
        allow_network=False,
    )
    assert res["valid"] is True
    assert res["core_compatible"] is False
    codes = {w["code"] for w in res["warnings"]}
    assert WarningCode.CORE_INCOMPATIBLE.value in codes
    assert "UNDECLARED_OPERATOR" in codes


async def test_input_modes_and_validate_and_require(ref_store: RefStore) -> None:
    validator = CopilotValidator(refs=ref_store, allow_network=False)

    # 0 or >1 sources -> SCHEMA_INVALID
    with pytest.raises(MaacpError) as exc_none:
        await validator.validate()
    assert exc_none.value.code == ErrorCode.SCHEMA_INVALID

    with pytest.raises(MaacpError) as exc_two:
        await validator.validate(json_data=_minimal_copilot(), copilot_ref="cop_abc")
    assert exc_two.value.code == ErrorCode.SCHEMA_INVALID

    # JSON string source + re-validate via copilot_ref
    raw_str = json.dumps(_minimal_copilot(), ensure_ascii=False)
    res1 = await validator.validate(json_data=raw_str)
    assert res1["valid"] is True
    ref_id = res1["copilot_ref"]

    res2 = await validator.validate(copilot_ref=ref_id)
    assert res2["valid"] is True

    # Invalid JSON string -> valid=False (not tool error)
    res_bad_json = await validator.validate(json_data="{broken json")
    assert res_bad_json["ok"] is True
    assert res_bad_json["valid"] is False

    # validate_and_require raises VALIDATION_REJECTED
    with pytest.raises(MaacpError) as exc_rej:
        await validator.validate_and_require(
            path=COPILOT_FIXTURES / "invalid_action_type.json"
        )
    assert exc_rej.value.code == ErrorCode.VALIDATION_REJECTED
    assert exc_rej.value.details is not None
    assert len(exc_rej.value.details["reasons"]) >= 1
