# SPDX-License-Identifier: AGPL-3.0-only
"""Comprehensive unit tests for W4b Group B MAA tasks (10 TaskSpecs, schemas, fixtures, goldens).

Covers:
- Roguelike, Reclamation, Copilot, SSSCopilot, ParadoxCopilot, Custom, SingleStep,
  VideoRecognition, OperProgress, StrongholdProtocol
- JSON Schema 2020-12 validity, positive/negative cases, if/then constraints, runtime mutability
- Copilot/SSS/Paradox whitelist verification, v2->v3 migration, ref/json/filename/list prepare
- Custom POLICY_STONE_GACHA verbatim presence & non-blocking GACHA_REQUESTED warning
- SingleStep action pure-whitelist verification
- VideoRecognition extension check & post-run cop_ ref registration
- OperProgress strict plan schema & complete immutability
- StrongholdProtocol V6 immutability & V10 missing key task handling
- Golden summary replay for all 10 tasks (>= 3 scenarios each)
"""

from __future__ import annotations

import json
import os
import time
from pathlib import Path
from typing import Any

import pytest
from jsonschema import Draft202012Validator

from maacp.config import Settings
from maacp.copilot.module_table import ModuleTable
from maacp.copilot.validate import CopilotValidator
from maacp.errors import ErrorCode, MaacpError, WarningCode
from maacp.paths import Paths
from maacp.store.refs import RefStore
from maacp.tasks.base import PrepareContext, TaskSpec
from maacp.tasks.copilot import CopilotTaskSpec
from maacp.tasks.custom import CustomTaskSpec
from maacp.tasks.oper_progress import OperProgressTaskSpec
from maacp.tasks.paradox_copilot import ParadoxCopilotTaskSpec
from maacp.tasks.policy import POLICY_STONE_GACHA
from maacp.tasks.reclamation import KEY_TASKS as RECLAMATION_KEY_TASKS
from maacp.tasks.reclamation import ReclamationTaskSpec
from maacp.tasks.roguelike import RoguelikeTaskSpec
from maacp.tasks.single_step import SingleStepTaskSpec
from maacp.tasks.sss_copilot import SSSCopilotTaskSpec
from maacp.tasks.stronghold_protocol import KEY_TASKS as STRONGHOLD_KEY_TASKS
from maacp.tasks.stronghold_protocol import StrongholdProtocolTaskSpec
from maacp.tasks.video_recognition import VideoRecognitionTaskSpec
from maacp.worker.backend import FakeScenarioLoader

FIXTURES_DIR = Path(__file__).resolve().parents[2] / "fixtures"
CORE_EVENTS_DIR = FIXTURES_DIR / "core_events"
GOLDEN_SUMMARIES_DIR = FIXTURES_DIR / "golden" / "summaries"
COPILOT_FIXTURES_DIR = FIXTURES_DIR / "copilot"
SCHEMAS_DIR = Path(__file__).resolve().parents[3] / "src" / "maacp" / "tasks" / "schemas"

GROUP_B_SPECS: list[TaskSpec] = [
    RoguelikeTaskSpec(),
    ReclamationTaskSpec(),
    CopilotTaskSpec(),
    SSSCopilotTaskSpec(),
    ParadoxCopilotTaskSpec(),
    CustomTaskSpec(),
    SingleStepTaskSpec(),
    VideoRecognitionTaskSpec(),
    OperProgressTaskSpec(),
    StrongholdProtocolTaskSpec(),
]

GROUP_B_SPEC_BY_TYPE: dict[str, TaskSpec] = {spec.type: spec for spec in GROUP_B_SPECS}


def _make_prepare_ctx(
    maacp_paths: Paths,
    test_settings: Settings,
    ref_store: RefStore,
    *,
    instance_id: str = "inst-1",
    core_version: str = "v6.23.5",
    services: Any = None,
) -> PrepareContext:
    return PrepareContext(
        instance_id=instance_id,
        paths=maacp_paths,
        settings=test_settings,
        refs=ref_store,
        core_version=core_version,
        services=services,
    )


def _load_copilot_fixture(name: str) -> dict[str, Any]:
    return json.loads((COPILOT_FIXTURES_DIR / name).read_text(encoding="utf-8"))


# ---------------------------------------------------------------------------
# 1. Cross-cutting contract tests across all 10 Group B TaskSpecs
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("spec", GROUP_B_SPECS, ids=lambda s: s.type)
def test_schema_contract_and_examples(spec: TaskSpec) -> None:
    assert isinstance(spec, TaskSpec)
    schema = spec.schema()

    # Valid JSON Schema Draft 2020-12
    Draft202012Validator.check_schema(schema)
    assert schema["$id"] == f"maa://schema/task/{spec.type}"
    assert schema["additionalProperties"] is True
    assert "enable" in schema["properties"]
    assert spec.notes()

    # Every example must validate cleanly
    examples = spec.examples()
    assert len(examples) >= 1
    for example in examples:
        validated = spec.validate(example)
        assert isinstance(validated, dict)

    # Unknown top-level parameter passes validation and emits UNKNOWN_PARAM warning
    with_unknown = {**examples[0], "future_core_flag": True}
    spec.validate(with_unknown)
    warns = spec.warnings(with_unknown)
    assert any(w["code"] == WarningCode.UNKNOWN_PARAM.value for w in warns)


@pytest.mark.parametrize("spec", GROUP_B_SPECS, ids=lambda s: s.type)
def test_schema_rejects_non_object(spec: TaskSpec) -> None:
    with pytest.raises(MaacpError) as exc_info:
        spec.validate(["not", "a", "dict"])  # type: ignore[arg-type]
    assert exc_info.value.code == ErrorCode.SCHEMA_INVALID


@pytest.mark.parametrize("spec", GROUP_B_SPECS, ids=lambda s: s.type)
def test_golden_summary_scenarios_exist_and_match(
    spec: TaskSpec,
    fake_scenario_loader: FakeScenarioLoader,
) -> None:
    events_dir = CORE_EVENTS_DIR / spec.type
    golden_dir = GOLDEN_SUMMARIES_DIR / spec.type
    assert events_dir.is_dir(), f"Missing core_events dir for {spec.type}"
    assert golden_dir.is_dir(), f"Missing golden summaries dir for {spec.type}"

    golden_files = sorted(golden_dir.glob("*.json"))
    assert len(golden_files) >= 3, f"{spec.type} must have >= 3 golden scenarios"
    scenario_names = {p.stem for p in golden_files}
    assert {"success", "failed", "stopped"}.issubset(scenario_names)

    for golden_path in golden_files:
        golden = json.loads(golden_path.read_text(encoding="utf-8"))
        assert golden["task_type"] == spec.type
        scenario = golden["scenario"]

        events = fake_scenario_loader.load(f"{spec.type}/{scenario}")
        assert len(events) >= 2

        parser = spec.new_parser()
        semantic_events = []
        for idx, evt in enumerate(events):
            ts = f"2026-12-19T10:00:{idx:02d}Z"
            semantic_events.extend(parser.feed(evt.msg, evt.details, ts))

        # progress() must always return a dict
        assert isinstance(parser.progress(), dict)

        common: dict[str, Any] = {
            "status": golden["status"],
            "params": golden["params"],
            "errors": [],
        }
        if isinstance(golden.get("common_extra"), dict):
            common.update(golden["common_extra"])

        actual_summary = spec.summarize(parser.state(), common)
        assert actual_summary == golden["summary"], (
            f"Summary mismatch for {spec.type}/{scenario}: "
            f"actual={actual_summary!r}, expected={golden['summary']!r}"
        )


# ---------------------------------------------------------------------------
# 2. Roguelike tests (6 themes, mode validation, all 6 if/then constraints)
# ---------------------------------------------------------------------------


class TestRoguelikeTaskSpec:
    @pytest.mark.parametrize(
        "theme",
        ["Phantom", "Mizuki", "Sami", "Sarkaz", "JieGarden", "BlackFlow"],
    )
    def test_all_six_themes_accepted(self, theme: str) -> None:
        spec = RoguelikeTaskSpec()
        validated = spec.validate({"theme": theme, "mode": 0})
        assert validated["theme"] == theme

    @pytest.mark.parametrize("bad_mode", [2, 3, -1, 999])
    def test_illegal_modes_rejected(self, bad_mode: int) -> None:
        spec = RoguelikeTaskSpec()
        with pytest.raises(MaacpError) as exc_info:
            spec.validate({"theme": "Phantom", "mode": bad_mode})
        assert exc_info.value.code == ErrorCode.SCHEMA_INVALID

    def test_all_fields_runtime_mutable(self) -> None:
        spec = RoguelikeTaskSpec()
        assert spec.immutable_fields == []
        assert "theme" in spec.runtime_mutable_fields
        assert "mode" in spec.runtime_mutable_fields
        assert "starts_count" in spec.runtime_mutable_fields

    @pytest.mark.parametrize(
        "params",
        [
            {"theme": "JieGarden", "mode": 20001, "find_playTime_target": 1},
            {"theme": "JieGarden", "mode": 20001, "find_playTime_target": 3},
            {
                "theme": "BlackFlow",
                "mode": 30003,
                "blackflow_start_animals": ["swaddled_cat", "piggy"],
                "blackflow_start_rewards": 4095,
            },
            {
                "theme": "BlackFlow",
                "mode": 30001,
                "blackflow_start_utopia": True,
                "blackflow_start_reward_priority": ["ingot"],
            },
            {"theme": "Sami", "mode": 5},
            {"theme": "Sarkaz", "mode": 10001},
            {"theme": "BlackFlow", "mode": 30001},
        ],
    )
    def test_conditional_constraints_positive(self, params: dict[str, Any]) -> None:
        spec = RoguelikeTaskSpec()
        assert spec.validate(params) == params

    @pytest.mark.parametrize(
        "params",
        [
            # mode=20001 requires theme=JieGarden + find_playTime_target
            {"theme": "Sami", "mode": 20001, "find_playTime_target": 1},
            {"mode": 20001, "find_playTime_target": 1},
            {"theme": "JieGarden", "mode": 20001},
            {"theme": "JieGarden", "mode": 20001, "find_playTime_target": 4},
            # mode=30003 requires BlackFlow + start_animals + start_rewards
            {
                "theme": "Sami",
                "mode": 30003,
                "blackflow_start_animals": ["cat"],
                "blackflow_start_rewards": 1,
            },
            {"theme": "BlackFlow", "mode": 30003, "blackflow_start_animals": ["cat"]},
            {"theme": "BlackFlow", "mode": 30003, "blackflow_start_rewards": 10},
            {
                "theme": "BlackFlow",
                "mode": 30003,
                "blackflow_start_animals": ["a", "b", "c"],
                "blackflow_start_rewards": 10,
            },
            {
                "theme": "BlackFlow",
                "mode": 30003,
                "blackflow_start_animals": ["a"],
                "blackflow_start_rewards": 4096,
            },
            # blackflow_start_utopia=true requires non-empty blackflow_start_reward_priority
            {"theme": "BlackFlow", "blackflow_start_utopia": True},
            {
                "theme": "BlackFlow",
                "blackflow_start_utopia": True,
                "blackflow_start_reward_priority": [],
            },
            # mode=5 => Sami
            {"theme": "Phantom", "mode": 5},
            {"mode": 5},
            # mode=10001 => Sarkaz
            {"theme": "Sami", "mode": 10001},
            {"mode": 10001},
            # mode=30001 => BlackFlow
            {"theme": "JieGarden", "mode": 30001},
            {"mode": 30001},
        ],
    )
    def test_conditional_constraints_negative(self, params: dict[str, Any]) -> None:
        spec = RoguelikeTaskSpec()
        with pytest.raises(MaacpError) as exc_info:
            spec.validate(params)
        assert exc_info.value.code == ErrorCode.SCHEMA_INVALID


# ---------------------------------------------------------------------------
# 3. Reclamation tests
# ---------------------------------------------------------------------------


class TestReclamationTaskSpec:
    @pytest.mark.parametrize(
        "params",
        [
            {},
            {"theme": "Fire", "mode": 0},
            {"theme": "Fire", "mode": 1},
            {"theme": "Tales", "mode": 0},
            {"theme": "Tales", "mode": 1},
            {"theme": "RelaunchAnchor", "mode": 16},
            {"theme": "RelaunchAnchor", "mode": 32},
            {"theme": "RelaunchAnchor", "mode": 48},
        ],
    )
    def test_valid_theme_mode_pairs(self, params: dict[str, Any]) -> None:
        spec = ReclamationTaskSpec()
        assert spec.validate(params) == params

    @pytest.mark.parametrize(
        "params",
        [
            {"theme": "UnknownTheme", "mode": 0},
            {"theme": "Tales", "mode": 2},
            {"theme": "Tales", "mode": 16},
            {"theme": "Fire", "mode": 32},
            {"theme": "RelaunchAnchor", "mode": 0},
            {"theme": "RelaunchAnchor", "mode": 1},
            {"mode": 16},  # missing RelaunchAnchor theme
        ],
    )
    def test_invalid_theme_mode_pairs(self, params: dict[str, Any]) -> None:
        spec = ReclamationTaskSpec()
        with pytest.raises(MaacpError) as exc_info:
            spec.validate(params)
        assert exc_info.value.code == ErrorCode.SCHEMA_INVALID

    def test_missing_key_tasks_returns_null(self) -> None:
        assert "loops" in RECLAMATION_KEY_TASKS
        assert "crafted" in RECLAMATION_KEY_TASKS
        spec = ReclamationTaskSpec(missing_key_groups={"crafted"})
        parser = spec.new_parser()
        summary = spec.summarize(
            parser.state(),
            {"status": "succeeded", "params": {"theme": "Tales", "mode": 0}},
        )
        assert summary["loops"] == 0
        assert summary["crafted"] is None


# ---------------------------------------------------------------------------
# 4. Copilot / SSSCopilot / ParadoxCopilot tests
# ---------------------------------------------------------------------------


class TestCopilotFamilyTaskSpecs:
    def test_copilot_one_of_enforcement(self) -> None:
        spec = CopilotTaskSpec()
        # Missing all 4 sources
        with pytest.raises(MaacpError) as exc_info:
            spec.validate({"loop_times": 1})
        assert exc_info.value.code == ErrorCode.SCHEMA_INVALID

        # Multiple sources simultaneously
        with pytest.raises(MaacpError) as exc_info2:
            spec.validate({"filename": "/a.json", "copilot_ref": "cop_123"})
        assert exc_info2.value.code == ErrorCode.SCHEMA_INVALID

        assert set(spec.maacp_extensions) == {"copilot_json", "copilot_ref"}
        assert "filename" in spec.immutable_fields
        assert "loop_times" in spec.immutable_fields
        assert "formation" in spec.runtime_mutable_fields

    def test_copilot_prepare_from_ref_json_filename_and_list(
        self,
        maacp_paths: Paths,
        test_settings: Settings,
        ref_store: RefStore,
    ) -> None:
        spec = CopilotTaskSpec()
        ctx = _make_prepare_ctx(maacp_paths, test_settings, ref_store)
        v3_doc = _load_copilot_fixture("valid_v3.json")

        # 1) copilot_ref with prts wrapper & attribution
        rec = ref_store.put_prts_copilot(
            20304,
            {"copilot": v3_doc, "attribution": {"uploader": "dragove", "uploader_id": "1"}},
            meta={"prts_id": 20304},
        )
        prepared = spec.prepare({"copilot_ref": rec.ref, "formation": True}, ctx)
        assert "copilot_ref" not in prepared.core_params
        assert "filename" in prepared.core_params
        mat_path = Path(prepared.core_params["filename"])
        assert mat_path.is_file()
        assert json.loads(mat_path.read_text(encoding="utf-8"))["stage_name"] == "main_01-07"
        assert prepared.metadata["copilot_items"][0]["prts_id"] == 20304
        assert prepared.metadata["copilot_items"][0]["attribution"]["uploader"] == "dragove"

        # 2) copilot_json (with unknown fields -> stripped & FIELD_DROPPED warning)
        unk_doc = _load_copilot_fixture("unknown_fields.json")
        prep_json = spec.prepare({"copilot_json": unk_doc}, ctx)
        assert any(w["code"] == WarningCode.FIELD_DROPPED.value for w in prep_json.warnings)
        cleaned = json.loads(Path(prep_json.core_params["filename"]).read_text(encoding="utf-8"))
        assert "custom_top_secret" not in cleaned
        assert "injected_action_field" not in cleaned["actions"][0]

        # 3) direct filename -> still validated, cleaned, and written to temp file!
        direct_path = COPILOT_FIXTURES_DIR / "unknown_fields.json"
        prep_direct = spec.prepare({"filename": str(direct_path)}, ctx)
        assert prep_direct.core_params["filename"] != str(direct_path)
        assert any(w["code"] == WarningCode.FIELD_DROPPED.value for w in prep_direct.warnings)
        cleaned_direct = json.loads(
            Path(prep_direct.core_params["filename"]).read_text(encoding="utf-8")
        )
        assert "custom_top_secret" not in cleaned_direct

        # 4) copilot_list with copilot_ref
        prep_list = spec.prepare(
            {
                "copilot_list": [
                    {"copilot_ref": rec.ref, "is_raid": True, "nav_name_override": "1-7"},
                ]
            },
            ctx,
        )
        assert len(prep_list.core_params["copilot_list"]) == 1
        item = prep_list.core_params["copilot_list"][0]
        assert "copilot_ref" not in item
        assert Path(item["filename"]).is_file()
        assert item["is_raid"] is True
        assert item["nav_name_override"] == "1-7"

    def test_copilot_prepare_v2_migration(
        self,
        maacp_paths: Paths,
        test_settings: Settings,
        ref_store: RefStore,
    ) -> None:
        class _DummyServices:
            def __init__(self, copilot: CopilotValidator) -> None:
                self.copilot = copilot

        table = ModuleTable(by_name={"银灰": ["", "X", "Y"], "夜莺": ["", "X"]})
        validator = CopilotValidator(
            refs=ref_store, paths=maacp_paths, module_table=table, allow_network=False
        )
        ctx = _make_prepare_ctx(
            maacp_paths,
            test_settings,
            ref_store,
            services=_DummyServices(validator),
        )
        spec = CopilotTaskSpec()
        v2_doc = _load_copilot_fixture("valid_v2.json")
        prepared = spec.prepare({"copilot_json": v2_doc}, ctx)
        migrated = json.loads(Path(prepared.core_params["filename"]).read_text(encoding="utf-8"))
        assert migrated["version"] == 3
        assert migrated["opers"][0]["requirements"]["module"] == 2  # Y -> 2
        assert migrated["opers"][1]["requirements"]["module"] == 0  # original -> 0
        assert migrated["groups"][0]["opers"][0]["requirements"]["module"] == 1  # X -> 1

    @pytest.mark.asyncio
    async def test_copilot_prepare_works_inside_running_event_loop(
        self,
        maacp_paths: Paths,
        test_settings: Settings,
        ref_store: RefStore,
    ) -> None:
        spec = CopilotTaskSpec()
        ctx = _make_prepare_ctx(maacp_paths, test_settings, ref_store)
        v3_doc = _load_copilot_fixture("valid_v3.json")
        prepared = spec.prepare({"copilot_json": v3_doc}, ctx)
        assert Path(prepared.core_params["filename"]).is_file()

    def test_copilot_rejects_invalid_action_via_json_and_direct_filename(
        self,
        maacp_paths: Paths,
        test_settings: Settings,
        ref_store: RefStore,
    ) -> None:
        spec = CopilotTaskSpec()
        ctx = _make_prepare_ctx(maacp_paths, test_settings, ref_store)
        bad_doc = _load_copilot_fixture("invalid_action_type.json")

        with pytest.raises(MaacpError) as exc_info:
            spec.prepare({"copilot_json": bad_doc}, ctx)
        assert exc_info.value.code == ErrorCode.VALIDATION_REJECTED

        with pytest.raises(MaacpError) as exc_info2:
            spec.prepare({"filename": str(COPILOT_FIXTURES_DIR / "invalid_action_type.json")}, ctx)
        assert exc_info2.value.code == ErrorCode.VALIDATION_REJECTED

    def test_copilot_missing_ref_raises_ref_not_found(
        self,
        maacp_paths: Paths,
        test_settings: Settings,
        ref_store: RefStore,
    ) -> None:
        spec = CopilotTaskSpec()
        ctx = _make_prepare_ctx(maacp_paths, test_settings, ref_store)
        with pytest.raises(MaacpError) as exc_info:
            spec.prepare({"copilot_ref": "cop_does_not_exist"}, ctx)
        assert exc_info.value.code == ErrorCode.REF_NOT_FOUND

    def test_sss_copilot_prepare_and_reject(
        self,
        maacp_paths: Paths,
        test_settings: Settings,
        ref_store: RefStore,
    ) -> None:
        spec = SSSCopilotTaskSpec()
        ctx = _make_prepare_ctx(maacp_paths, test_settings, ref_store)
        sss_doc = _load_copilot_fixture("valid_sss.json")

        prepared = spec.prepare({"copilot_json": sss_doc, "loop_times": 3}, ctx)
        assert Path(prepared.core_params["filename"]).is_file()
        assert prepared.core_params["loop_times"] == 3
        assert "loop_times" in spec.runtime_mutable_fields
        assert "filename" in spec.immutable_fields

        # Standard v3 copilot (not type=SSS) must be rejected by SSSCopilot
        v3_doc = _load_copilot_fixture("valid_v3.json")
        with pytest.raises(MaacpError) as exc_info:
            spec.prepare({"copilot_json": v3_doc}, ctx)
        assert exc_info.value.code == ErrorCode.VALIDATION_REJECTED

    def test_paradox_copilot_list_copilot_ref_defaults_id_to_prts_id(
        self,
        maacp_paths: Paths,
        test_settings: Settings,
        ref_store: RefStore,
    ) -> None:
        spec = ParadoxCopilotTaskSpec()
        ctx = _make_prepare_ctx(maacp_paths, test_settings, ref_store)
        v3_doc = _load_copilot_fixture("valid_v3.json")
        rec = ref_store.put_prts_copilot(30099, v3_doc, meta={"prts_id": 30099})

        prepared = spec.prepare(
            {
                "list": [
                    {"copilot_ref": rec.ref},
                    {"id": "custom-id", "copilot_ref": rec.ref},
                ]
            },
            ctx,
        )
        core_list = prepared.core_params["list"]
        assert len(core_list) == 2
        assert core_list[0]["id"] == "30099"
        assert "copilot_ref" not in core_list[0]
        assert Path(core_list[0]["filename"]).is_file()
        assert core_list[1]["id"] == "custom-id"


# ---------------------------------------------------------------------------
# 5. Custom tests (POLICY_STONE_GACHA verbatim + non-blocking GACHA_REQUESTED)
# ---------------------------------------------------------------------------


class TestCustomTaskSpec:
    def test_policy_stone_gacha_verbatim_in_schema_and_file(self) -> None:
        spec = CustomTaskSpec()
        schema = spec.schema()
        assert POLICY_STONE_GACHA in schema["description"]
        assert POLICY_STONE_GACHA in schema["properties"]["task_names"]["description"]

        raw_schema = json.loads((SCHEMAS_DIR / "Custom.json").read_text(encoding="utf-8"))
        assert POLICY_STONE_GACHA in raw_schema["description"]
        assert POLICY_STONE_GACHA in raw_schema["properties"]["task_names"]["description"]

    @pytest.mark.parametrize(
        "task_names",
        [
            ["GachaOnce"],
            ["GachaTenTimes"],
            ["EventShopBuy", "CustomGachaPull"],
        ],
    )
    def test_gacha_requested_warning_never_blocks(
        self,
        task_names: list[str],
        maacp_paths: Paths,
        test_settings: Settings,
        ref_store: RefStore,
    ) -> None:
        spec = CustomTaskSpec()
        ctx = _make_prepare_ctx(maacp_paths, test_settings, ref_store)
        prepared = spec.prepare({"task_names": task_names}, ctx)
        assert prepared.core_params["task_names"] == task_names
        assert any(w["code"] == WarningCode.GACHA_REQUESTED.value for w in prepared.warnings)

        summary = spec.summarize(
            spec.new_parser().state(),
            {"status": "succeeded", "params": {"task_names": task_names}},
        )
        assert summary["gacha_requested"] is True

    def test_non_gacha_no_warning_and_custom_params(self) -> None:
        spec = CustomTaskSpec()
        params = {
            "task_names": ["PixelPaint"],
            "params": {
                "pixel_paint": {
                    "groups": [{"color": 0, "points": [[1, 2], [3, 4]]}],
                    "swipe": False,
                    "grid_delay": 20,
                },
                "auto_raise_potential": {"use_normal_token": True},
                "event_shop": {"blacklist": ["技巧概要"]},
            },
        }
        spec.validate(params)
        warns = spec.warnings(params)
        assert not any(w["code"] == WarningCode.GACHA_REQUESTED.value for w in warns)

        # Invalid pixel_paint color (> 39)
        bad_params = {
            "task_names": ["PixelPaint"],
            "params": {
                "pixel_paint": {
                    "groups": [{"color": 40, "points": [[0, 0]]}],
                }
            },
        }
        with pytest.raises(MaacpError) as exc_info:
            spec.validate(bad_params)
        assert exc_info.value.code == ErrorCode.SCHEMA_INVALID


# ---------------------------------------------------------------------------
# 6. SingleStep tests
# ---------------------------------------------------------------------------


class TestSingleStepTaskSpec:
    def test_schema_subtypes_and_action_whitelist(
        self,
        maacp_paths: Paths,
        test_settings: Settings,
        ref_store: RefStore,
    ) -> None:
        spec = SingleStepTaskSpec()
        ctx = _make_prepare_ctx(maacp_paths, test_settings, ref_store)

        # Valid stage, start, action (with extra unknown field stripped)
        prep_stage = spec.prepare(
            {"subtype": "stage", "details": {"stage_name": "main_01-07"}},
            ctx,
        )
        assert prep_stage.core_params["type"] == "copilot"

        prep_start = spec.prepare({"subtype": "start"}, ctx)
        assert prep_start.core_params["subtype"] == "start"

        prep_action = spec.prepare(
            {
                "subtype": "action",
                "details": {
                    "type": "部署",
                    "name": "棘刺",
                    "location": [6, 3],
                    "direction": "左",
                    "malicious_extra": "drop-me",
                },
            },
            ctx,
        )
        assert "malicious_extra" not in prep_action.core_params["details"]
        assert any(w["code"] == WarningCode.FIELD_DROPPED.value for w in prep_action.warnings)

        # Invalid subtype
        with pytest.raises(MaacpError) as exc_sub:
            spec.validate({"subtype": "invalid"})
        assert exc_sub.value.code == ErrorCode.SCHEMA_INVALID

        # Missing stage_name when subtype=stage
        with pytest.raises(MaacpError) as exc_stage:
            spec.validate({"subtype": "stage", "details": {}})
        assert exc_stage.value.code == ErrorCode.SCHEMA_INVALID

        # Illegal action type -> VALIDATION_REJECTED
        with pytest.raises(MaacpError) as exc_act:
            spec.prepare(
                {
                    "subtype": "action",
                    "details": {"type": "ExecShell", "cmd": "rm -rf /"},
                },
                ctx,
            )
        assert exc_act.value.code == ErrorCode.VALIDATION_REJECTED

        # Out-of-bounds Deploy coordinates -> VALIDATION_REJECTED
        with pytest.raises(MaacpError) as exc_coord:
            spec.prepare(
                {
                    "subtype": "action",
                    "details": {
                        "type": "Deploy",
                        "name": "棘刺",
                        "location": [99, 99],
                        "direction": "Left",
                    },
                },
                ctx,
            )
        assert exc_coord.value.code == ErrorCode.VALIDATION_REJECTED


# ---------------------------------------------------------------------------
# 7. VideoRecognition tests
# ---------------------------------------------------------------------------


class TestVideoRecognitionTaskSpec:
    def test_prepare_checks_file_exists_and_extension(
        self,
        tmp_path: Path,
        maacp_paths: Paths,
        test_settings: Settings,
        ref_store: RefStore,
    ) -> None:
        spec = VideoRecognitionTaskSpec()
        ctx = _make_prepare_ctx(maacp_paths, test_settings, ref_store)

        # Missing file
        with pytest.raises(MaacpError) as exc_missing:
            spec.prepare({"filename": str(tmp_path / "missing.mp4")}, ctx)
        assert exc_missing.value.code == ErrorCode.SCHEMA_INVALID

        # Bad extension
        txt_file = tmp_path / "notes.txt"
        txt_file.write_text("not a video", encoding="utf-8")
        with pytest.raises(MaacpError) as exc_ext:
            spec.prepare({"filename": str(txt_file)}, ctx)
        assert exc_ext.value.code == ErrorCode.SCHEMA_INVALID

        # Valid extension
        mp4_file = tmp_path / "clear.mp4"
        mp4_file.write_bytes(b"\x00\x00\x00\x18ftypmp42")
        prepared = spec.prepare({"filename": str(mp4_file)}, ctx)
        assert prepared.core_params["filename"] == str(mp4_file)
        assert prepared.metadata["scan_dir"] == str(maacp_paths.core_user_dir("inst-1"))

    def test_post_run_scan_registers_new_copilot_as_cop_ref(
        self,
        tmp_path: Path,
        maacp_paths: Paths,
        test_settings: Settings,
        ref_store: RefStore,
    ) -> None:
        spec = VideoRecognitionTaskSpec()
        ctx = _make_prepare_ctx(maacp_paths, test_settings, ref_store, instance_id="vid-inst")
        user_dir = maacp_paths.core_user_dir("vid-inst")
        user_dir.mkdir(parents=True, exist_ok=True)

        # Pre-existing JSON file should be ignored by baseline snapshot
        old_json = user_dir / "old_copilot.json"
        old_json.write_text(
            json.dumps(_load_copilot_fixture("valid_v3.json"), ensure_ascii=False),
            encoding="utf-8",
        )
        old_mtime = time.time() - 60
        os.utime(old_json, (old_mtime, old_mtime))

        mp4_file = tmp_path / "run.mkv"
        mp4_file.write_bytes(b"dummy-mkv")
        prepared = spec.prepare({"filename": str(mp4_file)}, ctx)

        # Simulate MaaCore writing a newly recognized copilot JSON during the run
        new_json = user_dir / "output" / "recognized_main_01-07.json"
        new_json.parent.mkdir(parents=True, exist_ok=True)
        new_json.write_text(
            json.dumps(_load_copilot_fixture("valid_v3.json"), ensure_ascii=False),
            encoding="utf-8",
        )

        parser = spec.new_parser()
        summary = spec.summarize(
            parser.state(),
            {
                "status": "succeeded",
                "params": prepared.core_params,
                "metadata": prepared.metadata,
                "refs": ref_store,
                "paths": maacp_paths,
            },
        )
        assert summary["output_file"] == str(new_json)
        assert isinstance(summary["copilot_ref"], str)
        assert summary["copilot_ref"].startswith("cop_")

        record, stored_doc = ref_store.get(summary["copilot_ref"])
        assert record.kind == "copilot"
        assert stored_doc["stage_name"] == "main_01-07"


# ---------------------------------------------------------------------------
# 8. OperProgress tests
# ---------------------------------------------------------------------------


class TestOperProgressTaskSpec:
    def test_fully_immutable_and_description(self) -> None:
        spec = OperProgressTaskSpec()
        assert spec.runtime_mutable_fields == []
        assert set(spec.immutable_fields) == {"enable", "plans"}
        assert "龙门币" in spec.schema()["description"]

    @pytest.mark.parametrize(
        "bad_params",
        [
            {"plans": []},
            {"plans": [{"name": ""}]},
            {"plans": [{"name": "银灰", "extra_key": 1}]},
            {"plans": [{"name": "阿米娅", "role": "InvalidRole"}]},
            {"plans": [{"name": "银灰", "elite": 0}]},
            {"plans": [{"name": "银灰", "elite": 3}]},
            {"plans": [{"name": "银灰", "skill_level": 1}]},
            {"plans": [{"name": "银灰", "skill_level": 8}]},
            {"plans": [{"name": "银灰", "skill_mastery": [0, 1]}]},
            {"plans": [{"name": "银灰", "skill_mastery": [0, 1, 2, 3]}]},
            {"plans": [{"name": "银灰", "skill_mastery": [0, 4, 0]}]},
            {"plans": [{"name": "银灰", "skill_mastery": [-1, 0, 0]}]},
        ],
    )
    def test_invalid_plans_rejected(self, bad_params: dict[str, Any]) -> None:
        spec = OperProgressTaskSpec()
        with pytest.raises(MaacpError) as exc_info:
            spec.validate(bad_params)
        assert exc_info.value.code == ErrorCode.SCHEMA_INVALID


# ---------------------------------------------------------------------------
# 9. StrongholdProtocol tests
# ---------------------------------------------------------------------------


class TestStrongholdProtocolTaskSpec:
    def test_v6_default_immutable_and_schema_bounds(self) -> None:
        spec = StrongholdProtocolTaskSpec()
        assert spec.runtime_mutable_fields == []
        assert set(spec.immutable_fields) == {
            "attempts",
            "enable",
            "mode",
            "runs",
            "target",
            "theme",
        }
        assert "wins" in STRONGHOLD_KEY_TASKS
        assert "attempts" in STRONGHOLD_KEY_TASKS

        for bad in (
            {"mode": "unknown"},
            {"theme": "Other"},
            {"target": 4},
            {"runs": 0},
            {"attempts": -1},
        ):
            with pytest.raises(MaacpError) as exc_info:
                spec.validate(bad)
            assert exc_info.value.code == ErrorCode.SCHEMA_INVALID

    def test_missing_key_tasks_returns_null(self) -> None:
        spec = StrongholdProtocolTaskSpec(missing_key_groups={"wins"})
        parser = spec.new_parser()
        summary = spec.summarize(
            parser.state(),
            {"status": "succeeded", "params": {"mode": "badge", "theme": "Alliance"}},
        )
        assert summary["wins"] is None
        assert summary["attempts"] == 0
