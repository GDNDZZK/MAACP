# SPDX-License-Identifier: AGPL-3.0-only
"""Unit tests for v2 -> v3 module migration, ModuleTable cache, and SSS copilot validation."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import httpx
import respx

from maacp.copilot import (
    DEFAULT_UNIEQUIP_URL,
    CopilotValidator,
    ModuleTable,
    ModuleTableStore,
    build_module_table_from_uniequip,
    migrate_v2_to_v3,
    validate_copilot,
)
from maacp.errors import WarningCode
from maacp.gamedata.battle_data import BattleDataIndex
from maacp.paths import Paths
from maacp.store.refs import RefStore

COPILOT_FIXTURES = Path(__file__).resolve().parents[2] / "fixtures" / "copilot"


def _sample_battle_data() -> BattleDataIndex:
    idx = BattleDataIndex(loaded=True)
    idx.add_operator("银灰", char_id="char_172_svrash")
    idx.add_operator("艾雅法拉", char_id="char_180_amgoat")
    idx.add_operator("夜莺", char_id="char_179_cgbird")
    idx.add_operator("异客", char_id="char_472_pasngr")
    return idx


def _sample_uniequip_payload() -> dict[str, Any]:
    return {
        "charEquip": {
            "char_172_svrash": ["eq_orig", "eq_x", "eq_y"],
            "char_180_amgoat": ["eq_orig", "eq_x"],
            "char_179_cgbird": ["eq_orig", "eq_a", "eq_d", "eq_unknown"],
        },
        "equipDict": {
            "eq_orig": {"typeName1": "ORIGINAL", "typeName2": None},
            "eq_x": {"typeName1": "CHA", "typeName2": "X"},
            "eq_y": {"typeName1": "CHA", "typeName2": "Y"},
            "eq_a": {"typeName1": "CHA", "typeName2": "A"},
            "eq_d": {"typeName1": "CHA", "typeName2": "D"},
            "eq_unknown": {"typeName1": "CHA", "typeName2": "Z"},
        },
    }


def test_build_module_table_from_uniequip() -> None:
    battle = _sample_battle_data()
    table = build_module_table_from_uniequip(_sample_uniequip_payload(), battle_data=battle)
    assert table.lookup("银灰") == ["", "X", "Y"]
    assert table.lookup("char_172_svrash") == ["", "X", "Y"]
    assert table.lookup("夜莺") == ["", "A", "D", "Z"]


async def test_v2_migration_online_with_module_table(ref_store: RefStore) -> None:
    battle = _sample_battle_data()
    table = build_module_table_from_uniequip(_sample_uniequip_payload(), battle_data=battle)

    res = await validate_copilot(
        path=COPILOT_FIXTURES / "valid_v2.json",
        refs=ref_store,
        module_table=table,
        battle_data=battle,
        include_cleaned=True,
    )
    assert res["valid"] is True
    assert res["migrated_from"] == 2
    assert res["warnings"] == []
    cleaned = res["cleaned"]
    assert cleaned["version"] == 3
    # 银灰 index=2 -> Y -> 2
    assert cleaned["opers"][0]["requirements"]["module"] == 2
    # 艾雅法拉 index=0 -> 0
    assert cleaned["opers"][1]["requirements"]["module"] == 0
    # 夜莺 (in groups[0].opers[0]) index=1 -> A -> 3
    assert cleaned["groups"][0]["opers"][0]["requirements"]["module"] == 3


async def test_v2_migration_offline_fallback_sets_minus_one_and_warns() -> None:
    res = await validate_copilot(
        path=COPILOT_FIXTURES / "valid_v2.json",
        module_table=None,
        allow_network=False,
        include_cleaned=True,
    )
    assert res["valid"] is True
    assert res["migrated_from"] == 2
    cleaned = res["cleaned"]
    assert cleaned["version"] == 3
    assert cleaned["opers"][0]["requirements"]["module"] == -1
    assert cleaned["opers"][1]["requirements"]["module"] == -1
    assert cleaned["groups"][0]["opers"][0]["requirements"]["module"] == -1
    assert all(w["code"] == WarningCode.MODULE_UNVERIFIED.value for w in res["warnings"])
    assert len(res["warnings"]) == 3


def test_v2_migration_out_of_bounds_and_unknown_letter_and_unspecified() -> None:
    battle = _sample_battle_data()
    table = build_module_table_from_uniequip(_sample_uniequip_payload(), battle_data=battle)
    doc = {
        "version": 2,
        "stage_name": "main_01-07",
        "minimum_required": "v4.0.0",
        "opers": [
            {"name": "银灰", "requirements": {"module": 9}},       # out of bounds -> -1 + warn
            {"name": "夜莺", "requirements": {"module": 2}},       # D -> 4
            {"name": "夜莺", "requirements": {"module": 3}},       # Z -> -1 + warn
            {"name": "艾雅法拉", "requirements": {"module": -1}},  # -1 stays -1, no warn
            {"name": "未知干员", "requirements": {"module": 1}},   # not found -> -1 + warn
        ],
        "actions": [],
    }
    migrated, migrated_from, warnings = migrate_v2_to_v3(
        doc, module_table=table, battle_data=battle
    )
    assert migrated_from == 2
    assert migrated["version"] == 3
    mods = [op["requirements"]["module"] for op in migrated["opers"]]
    assert mods == [-1, 4, -1, -1, -1]
    assert len(warnings) == 3
    assert all(w["code"] == WarningCode.MODULE_UNVERIFIED.value for w in warnings)


@respx.mock
async def test_module_table_store_fetches_caches_and_expires(maacp_paths: Paths) -> None:
    battle = _sample_battle_data()
    route = respx.get(DEFAULT_UNIEQUIP_URL).mock(
        return_value=httpx.Response(200, json=_sample_uniequip_payload())
    )
    store = ModuleTableStore(paths=maacp_paths)

    t0 = datetime(2026, 12, 19, 10, 0, tzinfo=UTC)
    table1 = await store.get_or_fetch(battle_data=battle, now=t0)
    assert table1 is not None
    assert table1.lookup("银灰") == ["", "X", "Y"]
    assert route.call_count == 1
    assert store.cache_file is not None and store.cache_file.is_file()

    # Within 7 days -> served from cache without HTTP call
    table2 = await store.get_or_fetch(battle_data=battle, now=t0 + timedelta(days=6))
    assert table2 is not None
    assert route.call_count == 1

    # After 7 days -> re-fetches
    table3 = await store.get_or_fetch(battle_data=battle, now=t0 + timedelta(days=8))
    assert table3 is not None
    assert route.call_count == 2


@respx.mock
async def test_module_table_store_network_failure_degrades_gracefully(
    maacp_paths: Paths,
) -> None:
    respx.get(DEFAULT_UNIEQUIP_URL).mock(side_effect=httpx.ConnectError("offline"))
    store = ModuleTableStore(paths=maacp_paths)
    validator = CopilotValidator(paths=maacp_paths, module_table_store=store)

    res = await validator.validate(
        path=str(COPILOT_FIXTURES / "valid_v2.json"),
        include_cleaned=True,
    )
    assert res["valid"] is True
    assert res["migrated_from"] == 2
    assert any(w["code"] == WarningCode.MODULE_UNVERIFIED.value for w in res["warnings"])
    assert res["cleaned"]["opers"][0]["requirements"]["module"] == -1


async def test_sss_copilot_valid_and_invalid_cases(ref_store: RefStore) -> None:
    res = await validate_copilot(
        path=COPILOT_FIXTURES / "valid_sss.json",
        kind="sss",
        refs=ref_store,
        core_version="v6.23.5",
        include_cleaned=True,
    )
    assert res["valid"] is True
    assert res["kind"] == "sss"
    assert res["stage_name"] == "多索雷斯换水口"
    assert res["stats"] == {"opers": 1, "groups": 0, "actions": 2}
    assert res["copilot_ref"].startswith("cop_")

    # Extra unknown SSS fields -> dropped with FIELD_DROPPED
    sss_extra = {
        "type": "SSS",
        "stage_name": "铁砧",
        "unexpected_sss_key": "drop",
        "stages": [
            {
                "stage_name": "第1层",
                "extra_stage_key": 123,
                "actions": [{"type": "SpeedUp"}],
            }
        ],
    }
    res_extra = await validate_copilot(json_data=sss_extra, kind="sss", include_cleaned=True)
    assert res_extra["valid"] is True
    assert "unexpected_sss_key" not in res_extra["cleaned"]
    assert "extra_stage_key" not in res_extra["cleaned"]["stages"][0]
    assert len(res_extra["warnings"]) == 2
    assert all(w["code"] == WarningCode.FIELD_DROPPED.value for w in res_extra["warnings"])

    # Invalid SSS: wrong type + empty stages
    bad_sss = {"type": "NOT_SSS", "stage_name": "铁砧", "stages": []}
    res_bad = await validate_copilot(json_data=bad_sss, kind="sss")
    assert res_bad["valid"] is False
    assert len(res_bad["reasons"]) >= 2

    # Paradox kind uses standard copilot whitelist
    paradox_doc = {
        "version": 3,
        "stage_name": "paradox_amiya",
        "minimum_required": "v4.0.0",
        "actions": [{"type": "SkillDaemon"}],
    }
    res_paradox = await validate_copilot(json_data=paradox_doc, kind="paradox")
    assert res_paradox["valid"] is True
    assert res_paradox["kind"] == "paradox"


def test_module_table_lookup_case_and_battle_fallback() -> None:
    battle = _sample_battle_data()
    table = ModuleTable(by_char_id={"char_172_svrash": ["", "X", "Y"]}, by_name={})
    # Lookup by name falls back via battle_data char_id mapping
    assert table.lookup("银灰", battle_data=battle) == ["", "X", "Y"]
    assert table.lookup("  ", battle_data=battle) is None
