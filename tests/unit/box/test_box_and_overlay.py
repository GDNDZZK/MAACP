# SPDX-License-Identifier: AGPL-3.0-only
"""Unit tests for Box storage, `box_query`, and Recruit NEW/MAX potential overlay."""

from __future__ import annotations

import pytest

from maacp.box import BoxService, format_potential_badge
from maacp.daemon.services import BoxServiceProtocol
from maacp.errors import ErrorCode, MaacpError
from maacp.store.refs import RefStore


def _seed_box(service: BoxService) -> str:
    rec = service.save(
        device_uuid="uuid-main",
        instance_id="mumu-16384",
        ts="2026-12-19T09:00:00Z",
        all_opers=[
            {"id": "char_172_svrash", "name": "银灰", "rarity": 6, "own": True},
            {"id": "char_103_angel", "name": "能天使", "rarity": 6, "own": True},
            {"id": "char_179_cgbird", "name": "夜莺", "rarity": 6, "own": False},
            {"id": "char_002_amiya", "name": "阿米娅", "rarity": 5, "own": True},
            {"id": "char_151_myrtle", "name": "桃金娘", "rarity": 4, "own": True},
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
                "level": 60,
                "potential": 3,
            },
            {
                "id": "char_002_amiya",
                "name": "阿米娅",
                "rarity": 5,
                "own": True,
                "elite": 1,
                "level": 50,
                "potential": 6,
            },
            {
                "id": "char_151_myrtle",
                "name": "桃金娘",
                "rarity": 4,
                "own": True,
                "elite": 2,
                "level": 70,
                "potential": 5,
            },
        ],
    )
    return rec.ref


def test_box_service_satisfies_protocol(ref_store: RefStore) -> None:
    svc = BoxService(ref_store)
    assert isinstance(svc, BoxServiceProtocol)


def test_box_query_filters_and_latest_resolution(ref_store: RefStore) -> None:
    svc = BoxService(
        ref_store,
        instance_uuid_resolver=lambda iid: "uuid-main" if iid == "mumu-16384" else None,
    )
    box_ref = _seed_box(svc)

    assert svc.resolve_ref("latest") == box_ref
    assert svc.resolve_ref("latest:mumu-16384") == box_ref
    assert svc.resolve_ref("latest:uuid-main") == box_ref
    assert svc.resolve_ref(box_ref) == box_ref

    # Default owned=True
    owned_res = svc.query(box_ref="latest")
    assert owned_res["ok"] is True
    assert owned_res["box_ref"] == box_ref
    assert owned_res["total"] == 4
    assert all(item["own"] is True for item in owned_res["items"])

    # Filter unowned (owned=False)
    unowned_res = svc.query(box_ref="latest", owned=False)
    assert unowned_res["total"] == 1
    assert unowned_res["items"][0]["name"] == "夜莺"

    # Filter all (owned=None)
    all_res = svc.query(box_ref="latest", owned=None)
    assert all_res["total"] == 5

    # Filter by rarity & min_elite
    e2_6star = svc.query(box_ref="latest", rarity=[6], min_elite=2)
    assert e2_6star["total"] == 2
    assert [op["name"] for op in e2_6star["items"]] == ["银灰", "能天使"]

    # Filter by names
    by_name = svc.query(box_ref="latest", names=["桃金娘", "阿米娅"])
    assert by_name["total"] == 2
    assert {op["name"] for op in by_name["items"]} == {"桃金娘", "阿米娅"}

    # Pagination
    page1 = svc.query(box_ref="latest", limit=2, offset=0)
    page2 = svc.query(box_ref="latest", limit=2, offset=2)
    assert len(page1["items"]) == 2
    assert len(page2["items"]) == 2
    assert page1["items"][0]["id"] != page2["items"][0]["id"]


def test_recruit_overlay_new_max_and_potential_values(ref_store: RefStore) -> None:
    svc = BoxService(ref_store)
    _seed_box(svc)

    recruit_opers = [
        {"id": "char_179_cgbird", "name": "夜莺", "level": 6},        # unowned -> NEW
        {"id": "char_172_svrash", "name": "银灰", "level": 6},        # pot 6 -> MAX
        {"id": "char_103_angel", "name": "能天使", "level": 6},       # pot 3 -> mark None, pot 3
        {"name": "桃金娘", "level": 4},                               # matched by name, pot 5
        {"id": "char_999_ghost", "name": "未收录新干员", "level": 5},  # absent -> NEW
    ]

    overlaid = svc.overlay_recruit(recruit_opers, device_uuid="uuid-main")
    assert len(overlaid) == 5
    # Does not mutate input dicts
    assert "box" not in recruit_opers[0]

    # 夜莺 -> NEW
    assert overlaid[0]["box"] == {"owned": False, "potential": 0, "elite": 0, "mark": "NEW"}
    assert format_potential_badge(overlaid[0]["box"]) == "NEW"

    # 银灰 -> MAX
    assert overlaid[1]["box"] == {"owned": True, "potential": 6, "elite": 2, "mark": "MAX"}
    assert format_potential_badge(overlaid[1]["box"]) == "MAX"

    # 能天使 -> pot 3
    assert overlaid[2]["box"] == {"owned": True, "potential": 3, "elite": 2, "mark": None}
    assert format_potential_badge(overlaid[2]["box"]) == "3"

    # 桃金娘 -> matched by name, pot 5
    assert overlaid[3]["box"] == {"owned": True, "potential": 5, "elite": 2, "mark": None}
    assert format_potential_badge(overlaid[3]["box"]) == "5"

    # 未收录新干员 -> NEW
    assert overlaid[4]["box"] == {"owned": False, "potential": 0, "elite": 0, "mark": "NEW"}


def test_recruit_overlay_graceful_when_no_box_and_error_for_explicit_missing(
    ref_store: RefStore,
) -> None:
    svc = BoxService(ref_store)
    opers = [{"id": "char_172_svrash", "name": "银灰", "level": 6}]

    # Graceful when no Box exists and box_ref is None or "latest"
    res = svc.overlay_recruit(opers)
    assert res == [{"id": "char_172_svrash", "name": "银灰", "level": 6, "box": None}]

    res_latest = svc.overlay_recruit(opers, box_ref="latest")
    assert res_latest[0]["box"] is None

    # Explicit non-existent box_ref raises REF_NOT_FOUND
    with pytest.raises(MaacpError) as exc:
        svc.overlay_recruit(opers, box_ref="box_01NONEXISTENT")
    assert exc.value.code == ErrorCode.REF_NOT_FOUND
