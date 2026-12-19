# SPDX-License-Identifier: AGPL-3.0-only
"""Comprehensive unit & golden-summary tests for Group A tasks, TaskRegistry, and key_tasks."""

from __future__ import annotations

import json
import sys
import types
from pathlib import Path
from typing import Any, ClassVar

import pytest

from maacp.box.store import BoxStore
from maacp.config import Settings
from maacp.depot.export import DepotExporter
from maacp.errors import ErrorCode, MaacpError, WarningCode
from maacp.instance.state import InstanceInfo, InstanceState
from maacp.paths import Paths
from maacp.runs.manager import CoreBackendRunDriver, RunManager
from maacp.runs.store import RunStore
from maacp.store.db import Database
from maacp.store.refs import RefStore
from maacp.tasks.award import AwardTaskSpec
from maacp.tasks.base import (
    EventParser,
    PrepareContext,
    SemanticEvent,
    TaskRegistryProtocol,
    TaskSpec,
    TaskType,
)
from maacp.tasks.fight import FightTaskSpec
from maacp.tasks.infrast import InfrastTaskSpec
from maacp.tasks.key_tasks import validate_key_tasks
from maacp.tasks.policy import POLICY_STONE_GACHA
from maacp.tasks.recruit import RecruitTaskSpec
from maacp.tasks.registry import GROUP_A_SPECS, build_default_registry
from maacp.worker.backend import FakeBackend

FIXTURES_ROOT = Path(__file__).resolve().parents[2] / "fixtures"
GOLDEN_ROOT = FIXTURES_ROOT / "golden" / "summaries"
INFRA_VALID_FIXTURE = FIXTURES_ROOT / "infra" / "valid_schedule.json"
INFRA_INVALID_FIXTURE = FIXTURES_ROOT / "infra" / "invalid_schedule.json"

GROUP_A_TASK_NAMES: tuple[str, ...] = (
    "StartUp",
    "CloseDown",
    "Fight",
    "Recruit",
    "Infrast",
    "Mall",
    "Award",
    "Depot",
    "OperBox",
    "SwitchTheme",
)


def _seed_sample_box(refs: RefStore, *, device_uuid: str = "dev-uuid-1") -> str:
    store = BoxStore(refs)
    rec = store.save(
        device_uuid=device_uuid,
        instance_id="mumu-16384",
        ts="2026-12-19T09:00:00Z",
        all_opers=[
            {"id": "char_172_svrash", "name": "银灰", "rarity": 6, "own": True},
            {"id": "char_179_cgbird", "name": "夜莺", "rarity": 6, "own": False},
            {"id": "char_103_angel", "name": "能天使", "rarity": 6, "own": True},
        ],
        own_opers=[
            {
                "id": "char_172_svrash",
                "name": "银灰",
                "rarity": 6,
                "own": True,
                "elite": 2,
                "level": 90,
                "potential": 6,
            },
            {
                "id": "char_103_angel",
                "name": "能天使",
                "rarity": 6,
                "own": True,
                "elite": 2,
                "level": 70,
                "potential": 3,
            },
        ],
    )
    return rec.ref


def _make_run_manager(
    *,
    db: Database,
    paths: Paths,
    settings: Settings,
    refs: RefStore,
    scenario: str,
) -> tuple[RunManager, CoreBackendRunDriver, FakeBackend]:
    driver = CoreBackendRunDriver()
    backend = FakeBackend(scenario=scenario)
    info = InstanceInfo(
        instance_id="mumu-16384",
        address="127.0.0.1:16384",
        state=InstanceState.IDLE,
        uuid="dev-uuid-1",
        core_version="v6.23.5",
    )
    driver.register_instance(info, backend)
    mgr = RunManager(
        driver=driver,
        registry=build_default_registry(strict=False),
        store=RunStore(db, paths),
        settings=settings,
        paths=paths,
        refs=refs,
    )
    return mgr, driver, backend


# ---------------------------------------------------------------------------
# 1. TaskRegistry & Dynamic W4b Discovery
# ---------------------------------------------------------------------------


def test_registry_group_a_and_protocol() -> None:
    registry = build_default_registry(strict=False)
    assert isinstance(registry, TaskRegistryProtocol)
    assert len(GROUP_A_SPECS) == 10
    for name in GROUP_A_TASK_NAMES:
        assert registry.has(name)
        spec = registry.get(name)
        assert spec.type == name
        schema = spec.schema()
        assert schema["$id"] == f"maa://schema/task/{name}"
        assert schema["type"] == "object"

    index_resp = registry.schema_response("*", core_version="v6.23.5")
    assert index_resp["ok"] is True
    indexed_types = {entry["type"] for entry in index_resp["tasks"]}
    assert set(GROUP_A_TASK_NAMES).issubset(indexed_types)

    fight_resp = registry.schema_response("Fight", core_version="v6.23.5")
    assert fight_resp["ok"] is True
    assert fight_resp["type"] == "Fight"
    assert "stage" in fight_resp["immutable_fields"]
    assert "times" in fight_resp["runtime_mutable_fields"]

    with pytest.raises(MaacpError) as exc:
        registry.get("NonExistentTask")
    assert exc.value.code == ErrorCode.SCHEMA_INVALID


def test_registry_dynamic_w4b_discovery(monkeypatch: pytest.MonkeyPatch) -> None:
    """Verify `build_default_registry` auto-discovers W4b modules when present."""

    class _DummyParser(EventParser):
        def feed(self, msg: int, details: dict[str, Any], ts: str) -> list[SemanticEvent]:
            return []

        def state(self) -> dict[str, Any]:
            return {}

    class _DummyRoguelikeSpec(TaskSpec):
        type: ClassVar[TaskType] = "Roguelike"
        title: ClassVar[str] = "集成战略"
        long_running: ClassVar[bool] = True
        summary_fields: ClassVar[tuple[str, ...]] = ("theme",)

        def schema(self) -> dict[str, Any]:
            return {"$id": "maa://schema/task/Roguelike", "type": "object", "properties": {}}

        def new_parser(self) -> EventParser:
            return _DummyParser()

        def summarize(self, parser_state: dict[str, Any], common: dict[str, Any]) -> dict[str, Any]:
            return {"theme": "Phantom"}

    fake_mod = types.ModuleType("maacp.tasks.roguelike")
    fake_mod.RoguelikeTaskSpec = _DummyRoguelikeSpec  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "maacp.tasks.roguelike", fake_mod)

    reg = build_default_registry(strict=False)
    assert reg.has("Roguelike")
    assert reg.get("Roguelike").title == "集成战略"


# ---------------------------------------------------------------------------
# 2. Fight Policy Warnings, Report Suppression & Schema Constraints
# ---------------------------------------------------------------------------


def test_fight_policy_text_and_non_blocking_warnings(
    maacp_paths: Paths,
    test_settings: Settings,
    ref_store: RefStore,
) -> None:
    spec = FightTaskSpec()
    schema = spec.schema()

    # Verbatim mandatory policy text in top-level description and stone field description
    assert POLICY_STONE_GACHA in schema["description"]
    assert POLICY_STONE_GACHA in schema["properties"]["stone"]["description"]
    assert "stage" in spec.immutable_fields
    assert "stone" in spec.runtime_mutable_fields
    assert "times" in spec.runtime_mutable_fields

    ctx = PrepareContext(
        instance_id="mumu-16384",
        paths=maacp_paths,
        settings=test_settings,
        refs=ref_store,
        device_uuid="dev-uuid-1",
    )

    # stone > 0 triggers STONE_USE_REQUESTED without blocking; report flags forced False
    prepared = spec.prepare(
        {
            "stage": "1-7",
            "stone": 3,
            "times": 5,
            "report_to_penguin": True,
            "report_to_yituliu": True,
            "future_core_flag": "abc",
        },
        ctx,
    )
    warn_codes = {w["code"] for w in prepared.warnings}
    assert WarningCode.STONE_USE_REQUESTED.value in warn_codes
    assert WarningCode.REPORT_NOT_SUPPORTED.value in warn_codes
    assert WarningCode.UNKNOWN_PARAM.value in warn_codes

    # stone is NOT blocked, unknown param passed through, report flags forced False
    assert prepared.core_params["stone"] == 3
    assert prepared.core_params["future_core_flag"] == "abc"
    assert prepared.core_params["report_to_penguin"] is False
    assert prepared.core_params["report_to_yituliu"] is False

    # Invalid series fails Schema validation
    with pytest.raises(MaacpError) as exc:
        spec.validate({"series": 99})
    assert exc.value.code == ErrorCode.SCHEMA_INVALID


# ---------------------------------------------------------------------------
# 3. Recruit Box Overlay & Extension Stripping
# ---------------------------------------------------------------------------


async def test_recruit_box_overlay_new_max_and_missing_ref(
    test_db: Database,
    maacp_paths: Paths,
    test_settings: Settings,
    ref_store: RefStore,
) -> None:
    box_ref = _seed_sample_box(ref_store, device_uuid="dev-uuid-1")
    mgr, _, backend = _make_run_manager(
        db=test_db,
        paths=maacp_paths,
        settings=test_settings,
        refs=ref_store,
        scenario="Recruit/success",
    )

    # Invalid explicit box_ref fails fast with REF_NOT_FOUND
    with pytest.raises(MaacpError) as exc_missing:
        await mgr.start(
            "mumu-16384",
            "Recruit",
            {"select": [4, 5, 6], "confirm": [3, 4], "box_ref": "box_does_not_exist"},
            wait_s=5.0,
        )
    assert exc_missing.value.code == ErrorCode.REF_NOT_FOUND

    # Valid run with box_ref="latest" strips x-maacp field and overlays NEW/MAX marks
    res = await mgr.start(
        "mumu-16384",
        "Recruit",
        {"select": [4, 5, 6], "confirm": [3, 4, 6], "refresh": True, "box_ref": "latest"},
        wait_s=5.0,
    )
    assert res["done"] is True
    assert res["state"] == "succeeded"
    # box_ref is stripped from core params (x-maacp)
    assert (
        "box_ref" not in res["summary"]["common"]["params"]
        or "box_ref" in RecruitTaskSpec().maacp_extensions
    )
    rec_summary = res["summary"]["Recruit"]
    assert rec_summary["box_ref"] == box_ref
    opers = rec_summary["slots"][0]["combos"][0]["opers"]
    by_name = {op["name"]: op["box"] for op in opers}
    assert by_name["银灰"] == {"owned": True, "potential": 6, "elite": 2, "mark": "MAX"}
    assert by_name["夜莺"] == {"owned": False, "potential": 0, "elite": 0, "mark": "NEW"}
    assert by_name["能天使"] == {"owned": True, "potential": 3, "elite": 2, "mark": None}
    assert backend is not None


# ---------------------------------------------------------------------------
# 4. Infrast infra_ref / infra_json Validation & Temp File Lifecycle
# ---------------------------------------------------------------------------


async def test_infrast_infra_ref_and_infra_json_prepare_and_validation(
    test_db: Database,
    maacp_paths: Paths,
    test_settings: Settings,
    ref_store: RefStore,
) -> None:
    valid_sched = json.loads(INFRA_VALID_FIXTURE.read_text(encoding="utf-8"))
    invalid_sched = json.loads(INFRA_INVALID_FIXTURE.read_text(encoding="utf-8"))

    spec = InfrastTaskSpec()
    # mode=10000 without plan_index or source fails Schema if/then constraint
    with pytest.raises(MaacpError) as exc_cond:
        spec.validate({"mode": 10000, "facility": ["Mfg", "Trade"]})
    assert exc_cond.value.code == ErrorCode.SCHEMA_INVALID

    ctx = PrepareContext(
        instance_id="mumu-16384",
        paths=maacp_paths,
        settings=test_settings,
        refs=ref_store,
        device_uuid="dev-uuid-1",
    )

    # Invalid infra_json fails prepare via maacp.infra.validate -> SCHEMA_INVALID
    with pytest.raises(MaacpError) as exc_invalid:
        spec.prepare(
            {
                "mode": 10000,
                "facility": ["Mfg", "Trade"],
                "plan_index": 0,
                "infra_json": invalid_sched,
            },
            ctx,
        )
    assert exc_invalid.value.code == ErrorCode.SCHEMA_INVALID

    # Valid infra_ref -> validated & materialized to temp file for Core `filename`
    infra_record = ref_store.put("infra", valid_sched, meta={"title": "test"})
    prepared = spec.prepare(
        {
            "mode": 10000,
            "facility": ["Mfg", "Trade", "Dorm"],
            "plan_index": 0,
            "infra_ref": infra_record.ref,
        },
        ctx,
    )
    assert "infra_ref" not in prepared.core_params
    assert "filename" in prepared.core_params
    temp_file = Path(prepared.core_params["filename"])
    assert temp_file.is_file()
    assert json.loads(temp_file.read_text(encoding="utf-8"))["title"] == valid_sched["title"]
    temp_file.unlink()

    # Full run with infra_json cleans up temp file on completion
    mgr, _, _ = _make_run_manager(
        db=test_db,
        paths=maacp_paths,
        settings=test_settings,
        refs=ref_store,
        scenario="Infrast/success",
    )
    res = await mgr.start(
        "mumu-16384",
        "Infrast",
        {
            "mode": 10000,
            "facility": ["Mfg", "Trade", "Dorm"],
            "plan_index": 0,
            "infra_json": valid_sched,
        },
        wait_s=5.0,
    )
    assert res["done"] is True
    assert res["summary"]["Infrast"]["plan_index"] == 0
    assert list(maacp_paths.files_dir.glob("infra_sched_*.json")) == []


# ---------------------------------------------------------------------------
# 5. Award Free Single Pull Note, Depot & OperBox RefStore Round-Trip
# ---------------------------------------------------------------------------


def test_award_free_recruit_annotation() -> None:
    spec = AwardTaskSpec()
    schema = spec.schema()
    assert "免费单抽" in schema["properties"]["recruit"]["description"]
    assert any("免费单抽" in note for note in spec.notes())


async def test_depot_and_operbox_persist_to_refstore_and_roundtrip(
    test_db: Database,
    maacp_paths: Paths,
    test_settings: Settings,
    ref_store: RefStore,
) -> None:
    # Depot -> RefStore -> DepotExporter round-trip
    mgr_depot, driver_depot, _ = _make_run_manager(
        db=test_db,
        paths=maacp_paths,
        settings=test_settings,
        refs=ref_store,
        scenario="Depot/success",
    )
    res_depot = await mgr_depot.start("mumu-16384", "Depot", {}, wait_s=5.0)
    depot_ref = res_depot["summary"]["Depot"]["depot_ref"]
    assert isinstance(depot_ref, str) and depot_ref.startswith("depot_")
    assert driver_depot.get_instance("mumu-16384").latest_refs["depot_ref"] == depot_ref

    exporter = DepotExporter(ref_store, paths=maacp_paths)
    exported = exporter.export(depot_ref, fmt="lolicon")
    assert exported["content"] == {"30012": 245, "30022": 88, "30062": 19}

    # OperBox -> RefStore -> BoxStore.query round-trip
    mgr_box, driver_box, _ = _make_run_manager(
        db=test_db,
        paths=maacp_paths,
        settings=test_settings,
        refs=ref_store,
        scenario="OperBox/success",
    )
    res_box = await mgr_box.start("mumu-16384", "OperBox", {}, wait_s=5.0)
    box_ref = res_box["summary"]["OperBox"]["box_ref"]
    assert isinstance(box_ref, str) and box_ref.startswith("box_")
    assert driver_box.get_instance("mumu-16384").latest_refs["box_ref"] == box_ref

    box_store = BoxStore(ref_store)
    queried = box_store.query(box_ref=box_ref, owned=True)
    assert queried["total"] == 3


# ---------------------------------------------------------------------------
# 6. Key Tasks Validation & KEY_TASK_MISSING Null Metric Fallback
# ---------------------------------------------------------------------------


async def test_key_tasks_resource_validation_and_null_fallback(
    tmp_path: Path,
    test_db: Database,
    maacp_paths: Paths,
    test_settings: Settings,
    ref_store: RefStore,
) -> None:
    res_dir = tmp_path / "resource"
    tasks_dir = res_dir / "tasks"
    tasks_dir.mkdir(parents=True)
    # Include StartGame & StartButton2, intentionally omit Mall's credit_fight & visit_friends
    (tasks_dir / "core.json").write_text(
        json.dumps(
            {
                "StartGame_Official": {},
                "StartButton2": {},
                "MedicineConfirm": {},
                "StoneConfirm": {},
                "MallShopping": {},
                "BuyConfirm": {},
            }
        ),
        encoding="utf-8",
    )

    validation = validate_key_tasks(resource_dirs=[res_dir])
    assert validation.resources_loaded is True
    assert validation.is_group_available("Fight", "start_battle") is True
    assert validation.is_group_available("Mall", "credit_fight") is False
    assert validation.is_group_available("Mall", "visit_friends") is False
    assert any(
        w["code"] == WarningCode.KEY_TASK_MISSING.value
        for w in validation.warnings_for_type("Mall")
    )

    # Run Mall with missing `credit_fight` key task -> returns null instead of False!
    driver = CoreBackendRunDriver()
    driver.register_instance(
        InstanceInfo(
            instance_id="mumu-16384",
            address="127.0.0.1:16384",
            state=InstanceState.IDLE,
            uuid="dev-uuid-1",
        ),
        FakeBackend(scenario="Mall/success"),
    )
    mgr = RunManager(
        driver=driver,
        registry=build_default_registry(strict=False),
        store=RunStore(test_db, maacp_paths),
        settings=test_settings,
        paths=maacp_paths,
        refs=ref_store,
        key_task_validation=validation,
    )
    res = await mgr.start("mumu-16384", "Mall", {}, wait_s=5.0)
    assert any(w["code"] == WarningCode.KEY_TASK_MISSING.value for w in res["warnings"])
    # visit_friends hit -> True; credit_fight had 0 hits and is missing -> None
    assert res["summary"]["Mall"]["visited_friends"] is True
    assert res["summary"]["Mall"]["credit_fight_done"] is None


# ---------------------------------------------------------------------------
# 7. 30 Golden Summary Scenarios (10 Group A Tasks × success / failed / stopped)
# ---------------------------------------------------------------------------

GOLDEN_CASES: list[tuple[str, str, dict[str, Any], bool]] = [
    # StartUp
    (
        "StartUp",
        "success",
        {"client_type": "Official", "start_game_enabled": True, "account_name": "doc"},
        False,
    ),
    (
        "StartUp",
        "failed",
        {"client_type": "Official", "start_game_enabled": True, "account_name": "doc"},
        False,
    ),
    ("StartUp", "stopped", {"client_type": "Official", "start_game_enabled": True}, False),
    # CloseDown
    ("CloseDown", "success", {"client_type": "Official"}, False),
    ("CloseDown", "failed", {"client_type": "Official"}, False),
    ("CloseDown", "stopped", {"client_type": "Official"}, False),
    # Fight
    ("Fight", "success", {"stage": "1-7", "times": 2, "medicine": 1, "stone": 0}, False),
    ("Fight", "failed", {"stage": "1-7", "times": 2}, False),
    ("Fight", "stopped", {"stage": "1-7", "times": 5}, False),
    # Recruit
    (
        "Recruit",
        "success",
        {"select": [4, 5, 6], "confirm": [3, 4, 6], "refresh": True, "box_ref": "latest"},
        True,
    ),
    ("Recruit", "failed", {"select": [4, 5, 6], "confirm": [3, 4]}, False),
    (
        "Recruit",
        "stopped",
        {"select": [4, 5, 6], "confirm": [3, 4], "preserve_tags": ["支援机械"]},
        False,
    ),
    # Infrast
    (
        "Infrast",
        "success",
        {
            "mode": 10000,
            "facility": ["Mfg", "Trade", "Dorm"],
            "plan_index": 0,
            "infra_json": "__VALID_INFRA__",
        },
        False,
    ),
    ("Infrast", "failed", {"mode": 0, "facility": ["Mfg", "Dorm"]}, False),
    ("Infrast", "stopped", {"mode": 0, "facility": ["Control", "Mfg"]}, False),
    # Mall
    ("Mall", "success", {"visit_friends": True, "shopping": True}, False),
    ("Mall", "failed", {"visit_friends": True, "shopping": True}, False),
    ("Mall", "stopped", {"visit_friends": True, "shopping": True}, False),
    # Award
    ("Award", "success", {"award": True, "mail": True, "recruit": True}, False),
    ("Award", "failed", {"award": True, "mail": True}, False),
    ("Award", "stopped", {"award": True, "mail": True}, False),
    # Depot
    ("Depot", "success", {}, False),
    ("Depot", "failed", {}, False),
    ("Depot", "stopped", {}, False),
    # OperBox
    ("OperBox", "success", {}, False),
    ("OperBox", "failed", {}, False),
    ("OperBox", "stopped", {}, False),
    # SwitchTheme
    ("SwitchTheme", "success", {"themes": ["罗德岛", "见行者"]}, False),
    ("SwitchTheme", "failed", {"themes": ["未知主题"]}, False),
    ("SwitchTheme", "stopped", {"themes": ["罗德岛"]}, False),
]


@pytest.mark.parametrize(
    ("task_type", "scenario", "raw_params", "seed_box"),
    GOLDEN_CASES,
    ids=[f"{t}-{s}" for t, s, _, _ in GOLDEN_CASES],
)
async def test_group_a_golden_summaries(
    task_type: str,
    scenario: str,
    raw_params: dict[str, Any],
    seed_box: bool,
    test_db: Database,
    maacp_paths: Paths,
    test_settings: Settings,
    ref_store: RefStore,
) -> None:
    if seed_box:
        _seed_sample_box(ref_store, device_uuid="dev-uuid-1")

    params = dict(raw_params)
    if params.get("infra_json") == "__VALID_INFRA__":
        params["infra_json"] = json.loads(INFRA_VALID_FIXTURE.read_text(encoding="utf-8"))

    mgr, _, _ = _make_run_manager(
        db=test_db,
        paths=maacp_paths,
        settings=test_settings,
        refs=ref_store,
        scenario=f"{task_type}/{scenario}",
    )

    res = await mgr.start("mumu-16384", task_type, params, wait_s=5.0)
    assert res["ok"] is True
    assert res["done"] is True

    golden_path = GOLDEN_ROOT / task_type / f"{scenario}.json"
    expected = json.loads(golden_path.read_text(encoding="utf-8"))

    assert res["state"] == expected["status"]
    assert res["summary"]["common"]["status"] == expected["status"]

    actual_task_summary = dict(res["summary"][task_type])
    expected_task_summary = dict(expected[task_type])

    # Normalize dynamic ULID refs when golden specifies placeholder
    if expected_task_summary.get("depot_ref") == "<depot_ref>":
        assert isinstance(actual_task_summary.get("depot_ref"), str)
        assert actual_task_summary["depot_ref"].startswith("depot_")
        actual_task_summary["depot_ref"] = "<depot_ref>"
    if expected_task_summary.get("box_ref") == "<box_ref>":
        assert isinstance(actual_task_summary.get("box_ref"), str)
        assert actual_task_summary["box_ref"].startswith("box_")
        actual_task_summary["box_ref"] = "<box_ref>"

    assert actual_task_summary == expected_task_summary
