# SPDX-License-Identifier: AGPL-3.0-only
"""Unit tests for gamedata: 04:00 server reset, weekday schedule, stages, items, battle_data."""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta, timezone

import pytest

from maacp.daemon.services import GameDataServiceProtocol
from maacp.errors import ErrorCode, MaacpError
from maacp.gamedata import (
    RESOURCE_OPEN_DAYS,
    GameDataService,
    game_day_date,
    game_weekday,
    is_resource_stage_open,
    item_lookup,
    load_battle_data,
    stage_catalog,
)
from maacp.paths import Paths


def test_gamedata_service_satisfies_protocol(maacp_paths: Paths) -> None:
    svc = GameDataService(maacp_paths)
    assert isinstance(svc, GameDataServiceProtocol)


@pytest.mark.parametrize(
    ("client_type", "utc_offset_hours"),
    [
        ("Official", 8),
        ("Bilibili", 8),
        ("txwy", 8),
        ("YoStarEN", -7),
        ("YoStarJP", 9),
        ("YoStarKR", 9),
    ],
)
def test_0400_daily_reset_boundary_across_all_servers(
    client_type: str,
    utc_offset_hours: int,
) -> None:
    """Verify exact 03:59:59 (previous day) vs 04:00:00 (new day) boundary for every server."""
    tz = timezone(timedelta(hours=utc_offset_hours))
    # 2026-12-22 is a Tuesday (ISO weekday 2); Monday is 2026-12-21 (ISO weekday 1)
    before_reset_local = datetime(2026, 12, 22, 3, 59, 59, tzinfo=tz)
    at_reset_local = datetime(2026, 12, 22, 4, 0, 0, tzinfo=tz)

    before_utc = before_reset_local.astimezone(UTC)
    at_utc = at_reset_local.astimezone(UTC)

    assert game_day_date(client_type, now=before_utc).isoformat() == "2026-12-21"
    assert game_weekday(client_type, now=before_utc) == 1  # Still Monday
    assert game_day_date(client_type, now=at_utc).isoformat() == "2026-12-22"
    assert game_weekday(client_type, now=at_utc) == 2  # Rolled over to Tuesday

    # CE (龙门币) opens Tue/Thu/Sat/Sun (2, 4, 6, 7) — closed Monday, open Tuesday
    assert is_resource_stage_open("CE-6", client_type, now=before_utc) is False
    assert is_resource_stage_open("CE-6", client_type, now=at_utc) is True

    # AP (采购凭证) opens Mon/Thu/Sat/Sun (1, 4, 6, 7) — open Monday, closed Tuesday
    assert is_resource_stage_open("AP-5", client_type, now=before_utc) is True
    assert is_resource_stage_open("AP-5", client_type, now=at_utc) is False


def test_all_resource_and_chip_stage_weekdays() -> None:
    # 2026-12-21 = Monday (ISO 1) .. 2026-12-27 = Sunday (ISO 7), at 12:00 UTC+8
    tz_cn = timezone(timedelta(hours=8))
    for series, expected_days in RESOURCE_OPEN_DAYS.items():
        code = f"{series}-1"
        actual_days = tuple(
            day
            for day in range(1, 8)
            if is_resource_stage_open(
                code,
                "Official",
                now=datetime(2026, 12, 20 + day, 12, 0, tzinfo=tz_cn).astimezone(UTC),
            )
        )
        assert actual_days == expected_days, f"Mismatch for {series}"


def test_stage_catalog_merges_local_stages_and_activity_and_all_open_window(
    maacp_paths: Paths,
) -> None:
    # Seed local core resource stages.json
    res_dir = maacp_paths.core_version_resource_dir("v6.23.5")
    res_dir.mkdir(parents=True, exist_ok=True)
    maacp_paths.core_current_json.write_text(
        json.dumps({"tag": "v6.23.5"}), encoding="utf-8"
    )
    (res_dir / "stages.json").write_text(
        json.dumps(
            {
                "main_01-07": {"code": "1-7", "name": "暴君", "category": "main"},
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )

    # Seed StageActivityV2.json with an active SideStory + resourceCollection window
    activity_payload = {
        "Official": {
            "resourceCollection": [
                {
                    "UtcStartTime": "2026-12-21T00:00:00Z",
                    "UtcExpireTime": "2026-12-22T00:00:00Z",
                }
            ],
            "sideStoryStage": [
                {
                    "Activity": "孤星复刻",
                    "Code": "CW-8",
                    "Value": "CW-8",
                    "StageId": "act25side_08",
                    "Name": "孤星 CW-8",
                    "DropHint": "酮凝集组",
                    "UtcStartTime": "2026-12-20T00:00:00Z",
                    "UtcExpireTime": "2026-12-30T00:00:00Z",
                },
                {
                    "Activity": "已结束活动",
                    "Code": "EX-OLD",
                    "Value": "EX-OLD",
                    "UtcStartTime": "2026-11-01T00:00:00Z",
                    "UtcExpireTime": "2026-11-10T00:00:00Z",
                },
            ],
        }
    }
    maacp_paths.stage_activity_json.write_text(
        json.dumps(activity_payload, ensure_ascii=False), encoding="utf-8"
    )

    # Monday 2026-12-21 12:00 UTC+8 (= 04:00 UTC): normally CE-6 is CLOSED on Monday,
    # but resourceCollection window is active -> CE-6 open_now MUST be True!
    during_window = datetime(2026, 12, 21, 4, 0, tzinfo=UTC)
    res = stage_catalog(
        query="CE-6",
        client_type="Official",
        now=during_window,
        paths=maacp_paths,
    )
    assert res["ok"] is True
    assert res["items"][0]["code"] == "CE-6"
    assert res["items"][0]["open_now"] is True

    # Activity stage open_today filter includes CW-8 and excludes EX-OLD
    res_act = stage_catalog(
        client_type="Official",
        open_today=True,
        include_activity=True,
        now=during_window,
        paths=maacp_paths,
        limit=100,
    )
    codes = {it["code"] for it in res_act["items"]}
    assert "CW-8" in codes
    assert "1-7" in codes
    assert "EX-OLD" not in codes

    # include_activity=False excludes CW-8
    res_no_act = stage_catalog(
        query="CW-8",
        include_activity=False,
        now=during_window,
        paths=maacp_paths,
    )
    assert res_no_act["items"] == []

    # Invalid client_type raises SCHEMA_INVALID
    with pytest.raises(MaacpError) as exc:
        stage_catalog(client_type="InvalidServer")
    assert exc.value.code == ErrorCode.SCHEMA_INVALID


def test_item_lookup_exact_alias_fuzzy_and_missing_resource(maacp_paths: Paths) -> None:
    # Graceful degradation when no item_index.json exists
    empty = item_lookup("固源岩", paths=maacp_paths)
    assert empty == {"ok": True, "items": []}

    # Seed item_index.json in resource overlay
    overlay_res = maacp_paths.resource_overlay_sha_dir("abc123") / "resource"
    overlay_res.mkdir(parents=True, exist_ok=True)
    maacp_paths.resource_overlay_current_json.write_text(
        json.dumps({"sha": "abc123"}), encoding="utf-8"
    )
    (overlay_res / "item_index.json").write_text(
        json.dumps(
            {
                "30012": {
                    "name": "固源岩",
                    "classifyType": "MATERIAL",
                    "sortId": 10002,
                    "alias": ["小石头", "源岩"],
                },
                "30013": {
                    "name": "固源岩组",
                    "classifyType": "MATERIAL",
                    "sortId": 10003,
                },
                "30062": {
                    "name": "装置",
                    "classifyType": "MATERIAL",
                    "sortId": 10020,
                },
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )

    svc = GameDataService(maacp_paths)

    # Exact ID
    by_id = svc.item_lookup("30012")
    assert by_id["items"][0]["item_id"] == "30012"
    assert by_id["items"][0]["name"] == "固源岩"

    # Alias lookup
    by_alias = svc.item_lookup("小石头")
    assert by_alias["items"][0]["item_id"] == "30012"

    # Subsequence fuzzy lookup ("固岩" -> "固源岩" / "固源岩组")
    by_fuzzy = svc.item_lookup("固岩")
    assert len(by_fuzzy["items"]) == 2
    assert by_fuzzy["items"][0]["name"] == "固源岩"


def test_battle_data_loading_precedence_and_graceful_degradation(maacp_paths: Paths) -> None:
    # Missing resource -> empty index, loaded=False
    empty_idx = load_battle_data(maacp_paths)
    assert empty_idx.loaded is False
    assert empty_idx.has_operator("阿米娅") is False

    # Base core resource vs overlay precedence
    base_res = maacp_paths.core_version_resource_dir("v6.23.5")
    base_res.mkdir(parents=True, exist_ok=True)
    maacp_paths.core_current_json.write_text(json.dumps({"tag": "v6.23.5"}), encoding="utf-8")
    (base_res / "battle_data.json").write_text(
        json.dumps({"operators": {"char_002_amiya": {"name": "旧阿米娅"}}}, ensure_ascii=False),
        encoding="utf-8",
    )

    overlay_res = maacp_paths.resource_overlay_sha_dir("sha999") / "resource"
    overlay_res.mkdir(parents=True, exist_ok=True)
    maacp_paths.resource_overlay_current_json.write_text(
        json.dumps({"sha": "sha999"}), encoding="utf-8"
    )
    (overlay_res / "battle_data.json").write_text(
        json.dumps(
            {
                "operators": {
                    "char_002_amiya": {"name": "阿米娅", "appellation": "Amiya"},
                    "char_172_svrash": {"name": "银灰"},
                },
                "stages": {
                    "main_01-07": {"code": "1-7", "name": "暴君"},
                },
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )

    idx = load_battle_data(maacp_paths)
    assert idx.loaded is True
    assert idx.has_operator("阿米娅") is True
    assert idx.has_operator("Amiya") is True
    assert idx.get_char_id("阿米娅") == "char_002_amiya"
    assert idx.get_operator_name("char_172_svrash") == "银灰"
    stage = idx.get_stage("1-7")
    assert stage is not None
    assert stage["stage_id"] == "main_01-07"
