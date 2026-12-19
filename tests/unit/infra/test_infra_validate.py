# SPDX-License-Identifier: AGPL-3.0-only
"""Unit tests for infrastructure schedule validation (`infra_validate`, MCP_SPEC.md §8)."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from maacp.daemon.services import InfraServiceProtocol
from maacp.errors import ErrorCode, MaacpError
from maacp.gamedata.battle_data import BattleDataIndex
from maacp.infra import InfraValidator, validate_infra
from maacp.paths import Paths
from maacp.store.refs import RefStore

INFRA_FIXTURES = Path(__file__).resolve().parents[2] / "fixtures" / "infra"


def test_infra_validator_satisfies_protocol(ref_store: RefStore, maacp_paths: Paths) -> None:
    validator = InfraValidator(refs=ref_store, paths=maacp_paths)
    assert isinstance(validator, InfraServiceProtocol)


def test_valid_schedule_fixture_passes_and_registers_ref(
    ref_store: RefStore,
    maacp_paths: Paths,
) -> None:
    res = validate_infra(
        path=str(INFRA_FIXTURES / "valid_schedule.json"),
        refs=ref_store,
        paths=maacp_paths,
    )
    assert res["ok"] is True
    assert res["valid"] is True
    assert res["errors"] == []
    assert len(res["plans"]) == 2
    assert res["plans"][0]["index"] == 0
    assert res["plans"][0]["name"] == "白班"
    assert res["plans"][0]["period"] == [["08:00", "20:00"]]
    assert "trading" in res["plans"][0]["facilities"]
    assert res["infra_ref"].startswith("infra_")

    # Re-validate directly via stored infra_ref
    res2 = validate_infra(infra_ref=res["infra_ref"], refs=ref_store, paths=maacp_paths)
    assert res2["valid"] is True


def test_invalid_schedule_fixture_catches_all_semantic_errors() -> None:
    res = validate_infra(path=str(INFRA_FIXTURES / "invalid_schedule.json"))
    assert res["ok"] is True
    assert res["valid"] is False
    messages = " | ".join(e["message"] for e in res["errors"])
    pointers = {e["pointer"] for e in res["errors"]}

    # Overlapping periods (08:00-16:00 vs 14:00-22:00)
    assert "overlap" in messages.lower()
    # Duplicate operator conflict (巫恋 in trading and manufacture)
    assert "巫恋" in messages
    # Unknown facility name
    assert "/plans/0/rooms/unknown_room" in pointers
    # Out-of-bounds drone index (index 3 > 1 configured trading room)
    assert "/plans/0/drones/index" in pointers


def test_midnight_wrap_period_overlap_and_zero_length() -> None:
    overlapping_wrap = {
        "plans": [
            {"name": "夜班", "period": [["22:00", "06:00"]], "rooms": {}},
            {"name": "早班", "period": [["05:00", "12:00"]], "rooms": {}},
        ]
    }
    res = validate_infra(json_data=overlapping_wrap)
    assert res["valid"] is False
    assert any("overlap" in e["message"].lower() for e in res["errors"])

    zero_len = {
        "plans": [
            {"name": "无效", "period": [["08:00", "08:00"]], "rooms": {}},
        ]
    }
    res_zero = validate_infra(json_data=zero_len)
    assert res_zero["valid"] is False
    assert any("zero-length" in e["message"].lower() for e in res_zero["errors"])


def test_empty_plans_and_schema_errors_and_plan_index() -> None:
    res_empty = validate_infra(json_data={"plans": []})
    assert res_empty["valid"] is False
    assert any(e["pointer"] == "/plans" for e in res_empty["errors"])

    # Schema error: missing required 'rooms'
    res_schema = validate_infra(json_data={"plans": [{"name": "缺房间"}]})
    assert res_schema["valid"] is False
    assert len(res_schema["errors"]) >= 1

    # Out of range plan_index
    valid_min = {"plans": [{"name": "唯一排班", "rooms": {"power": [{"operators": ["澄闪"]}]}}]}
    res_idx = validate_infra(json_data=valid_min, plan_index=2)
    assert res_idx["valid"] is False
    assert any("plan_index" in e["message"] for e in res_idx["errors"])


def test_candidates_and_skip_and_groups_do_not_trigger_duplicate_error() -> None:
    schedule = {
        "plans": [
            {
                "name": "灵活排班",
                "rooms": {
                    "trading": [
                        {"operators": ["巫恋"], "candidates": ["龙舌兰"]},
                        {"operators": ["巫恋"], "skip": True},
                    ],
                    "manufacture": [
                        {"operators": ["赤金组"], "use_operator_groups": True},
                        {"operators": ["赤金组"], "use_operator_groups": True},
                    ],
                    "dormitory": [
                        {"autofill": True, "candidates": ["巫恋", "龙舌兰"]},
                    ],
                },
            }
        ]
    }
    res = validate_infra(json_data=schedule)
    assert res["valid"] is True
    assert res["errors"] == []


def test_unknown_operator_name_warns_when_battle_data_loaded() -> None:
    battle = BattleDataIndex(loaded=True)
    battle.add_operator("巫恋", char_id="char_254_vodfox")
    battle.add_operator("龙舌兰", char_id="char_486_takila")

    schedule = {
        "plans": [
            {
                "name": "测试班",
                "Fiammetta": {"enable": True, "target": "不存在的干员A", "order": "pre"},
                "rooms": {
                    "trading": [{"operators": ["巫恋", "不存在的干员B"]}],
                },
            }
        ]
    }
    res = validate_infra(json_data=schedule, battle_data=battle)
    assert res["valid"] is True
    assert len(res["warnings"]) == 2
    assert all(w["code"] == "UNKNOWN_OPERATOR" for w in res["warnings"])


def test_invalid_inputs_and_json_string() -> None:
    with pytest.raises(MaacpError) as exc:
        validate_infra()
    assert exc.value.code == ErrorCode.SCHEMA_INVALID

    bad_str = validate_infra(json_data="{not valid json")
    assert bad_str["valid"] is False
    assert any("Invalid JSON" in e["message"] for e in bad_str["errors"])

    good_str = validate_infra(
        json_data=json.dumps({"plans": [{"name": "P0", "rooms": {}}]})
    )
    assert good_str["valid"] is True
