# SPDX-License-Identifier: AGPL-3.0-only
"""Unit tests for OperBox matching, fit scoring, ranking, and recommendation gaps."""

from __future__ import annotations

import pytest

from maacp.errors import ErrorCode, MaacpError
from maacp.prts.matching import (
    compute_recommendation_box_gap,
    parse_box_snapshot,
    rank_copilot_cards,
    resolve_box_snapshot,
    score_copilot_fit,
)
from maacp.store.refs import RefStore


def _sample_box() -> dict[str, object]:
    return {
        "device_uuid": "dev-001",
        "own_opers": [
            {"name": "羽毛笔", "elite": 2, "level": 60, "potential": 3, "rarity": 5},
            {"name": "煌", "elite": 2, "level": 70, "potential": 1, "rarity": 6},
            {"name": "夜莺", "elite": 2, "level": 40, "potential": 2, "rarity": 6},
            {"name": "白面鸮", "elite": 2, "level": 80, "potential": 6, "rarity": 5},
            {"name": "银灰", "elite": 1, "level": 50, "potential": 1, "rarity": 6},
        ],
    }


def test_full_fit_with_group_picks_highest_trained_and_marks_unverifiable() -> None:
    box = parse_box_snapshot(_sample_box())
    content = {
        "opers": [
            {"name": "煌", "requirements": {"elite": 2, "level": 60, "module": 1}},
            {"name": "羽毛笔", "requirements": {"elite": 2, "level": 40, "skill_level": 7}},
        ],
        "groups": [
            {
                "name": "任意群奶",
                "opers": [
                    {"name": "夜莺", "requirements": {"elite": 2, "level": 20}},
                    {"name": "白面鸮", "requirements": {"elite": 2, "level": 40}},
                ],
            }
        ],
    }
    fit = score_copilot_fit(content, box)
    assert fit["level"] == "full"
    assert fit["score"] == 1.0
    assert fit["missing"] == []
    assert fit["under_requirement"] == []
    # 白面鸮 (E2 80) beats 夜莺 (E2 40)
    assert fit["groups_resolved"] == {"任意群奶": "白面鸮"}
    assert "煌:module" in fit["unverifiable"]
    assert "羽毛笔:skill_level" in fit["unverifiable"]
    # 2/3 slots have unverifiable mastery/module -> confidence is low (or medium if <=50%)
    assert fit["confidence"] == "low"
    assert "OperBox" in fit["confidence_note"]


def test_high_confidence_when_all_requirements_verifiable() -> None:
    box = parse_box_snapshot(_sample_box())
    content = {
        "opers": [
            {"name": "羽毛笔", "requirements": {"elite": 1, "level": 80, "potential": 2}},
        ],
        "groups": [],
    }
    # 羽毛笔 is E2 60, which strictly exceeds E1 80!
    fit = score_copilot_fit(content, box)
    assert fit["level"] == "full"
    assert fit["score"] == 1.0
    assert fit["unverifiable"] == []
    assert fit["confidence"] == "high"


def test_one_missing_partial_and_none_levels() -> None:
    box = parse_box_snapshot(_sample_box())

    # 银灰 is only E1 50, needs E2 90 -> under_requirement -> one_missing
    fit_one = score_copilot_fit(
        {
            "opers": [
                {"name": "煌", "requirements": {"elite": 2, "level": 60}},
                {"name": "银灰", "requirements": {"elite": 2, "level": 90}},
            ],
            "groups": [],
        },
        box,
    )
    assert fit_one["level"] == "one_missing"
    assert fit_one["score"] == 0.5
    assert fit_one["missing"] == []
    assert len(fit_one["under_requirement"]) == 1
    assert fit_one["under_requirement"][0]["name"] == "银灰"

    # 1 satisfied, 2 missing -> partial
    fit_partial = score_copilot_fit(
        {
            "opers": [
                {"name": "煌"},
                {"name": "维什戴尔"},
                {"name": "玛恩纳"},
            ],
            "groups": [],
        },
        box,
    )
    assert fit_partial["level"] == "partial"
    assert fit_partial["missing"] == ["维什戴尔", "玛恩纳"]

    # 0 satisfied -> none
    fit_none = score_copilot_fit(
        {
            "opers": [{"name": "维什戴尔"}, {"name": "玛恩纳"}],
            "groups": [],
        },
        box,
    )
    assert fit_none["level"] == "none"
    assert fit_none["score"] == 0.0


def test_rank_copilot_cards_order() -> None:
    cards = [
        {
            "id": 1,
            "fit": {"level": "partial", "score": 0.5},
            "stats": {"rating_level": 10, "hot_score": 99.0, "views": 9999},
        },
        {
            "id": 2,
            "fit": {"level": "full", "score": 1.0},
            "stats": {"rating_level": 7, "hot_score": 10.0, "views": 100},
        },
        {
            "id": 3,
            "fit": {"level": "full", "score": 1.0},
            "stats": {"rating_level": 9, "hot_score": 5.0, "views": 50},
        },
        {
            "id": 4,
            "fit": {"level": "one_missing", "score": 0.8},
            "stats": {"rating_level": 8, "hot_score": 20.0, "views": 500},
        },
    ]
    ranked = rank_copilot_cards(cards)
    assert [c["id"] for c in ranked] == [3, 2, 4, 1]


def test_resolve_box_snapshot_from_ref_store(ref_store: RefStore) -> None:
    rec = ref_store.put("box", _sample_box(), device_uuid="dev-001", meta={"instance_id": "mumu-1"})

    ref_id, box = resolve_box_snapshot(rec.ref, refs=ref_store)
    assert ref_id == rec.ref
    assert box is not None and "羽毛笔" in box

    ref_latest, box_latest = resolve_box_snapshot("latest", refs=ref_store)
    assert ref_latest == rec.ref
    assert box_latest is not None

    ref_inst, box_inst = resolve_box_snapshot("latest:mumu-1", refs=ref_store)
    assert ref_inst == rec.ref
    assert box_inst is not None

    with pytest.raises(MaacpError) as exc_info:
        resolve_box_snapshot("latest:unknown-inst", refs=ref_store)
    assert exc_info.value.code == ErrorCode.REF_NOT_FOUND


def test_compute_recommendation_box_gap() -> None:
    box = parse_box_snapshot(_sample_box())
    branches = [{"target": {"elite": 2, "level": 90}}]

    owned_gap = compute_recommendation_box_gap("煌", branches, box)
    assert owned_gap == {
        "owned": True,
        "elite": 2,
        "level": 70,
        "potential": 1,
        "gap": {"elite": 0, "level": 20},
    }

    unowned_gap = compute_recommendation_box_gap("圣聆初雪", branches, box)
    assert unowned_gap == {
        "owned": False,
        "elite": 0,
        "level": 0,
        "potential": 0,
        "gap": {"elite": 2, "level": 90},
    }


def test_parse_box_snapshot_alternative_shapes() -> None:
    # all_opers with own=False filtered out
    box1 = parse_box_snapshot(
        {
            "all_opers": [
                {"name": "银灰", "own": True, "elite": 2, "level": 90, "potential": 6},
                {"name": "史尔特尔", "own": False, "elite": 0, "level": 1, "potential": 1},
            ]
        }
    )
    assert set(box1.keys()) == {"银灰"}

    # Direct list of operator dicts
    box2 = parse_box_snapshot([{"name": "煌", "elite": 2, "level": 60}])
    assert "煌" in box2 and box2["煌"].elite == 2

    # Dict keyed by operator name
    box3 = parse_box_snapshot({"夜莺": {"elite": 2, "level": 50, "own": True}})
    assert "夜莺" in box3 and box3["夜莺"].level == 50

    # Empty / None payload
    assert parse_box_snapshot(None) == {}


def test_unsatisfied_group_potential_and_inline_box_resolution(ref_store: RefStore) -> None:
    box = parse_box_snapshot(
        {
            "own_opers": [
                {"name": "夜莺", "elite": 1, "level": 30, "potential": 1},
                {"name": "煌", "elite": 2, "level": 60, "potential": 1},
            ]
        }
    )
    # Empty copilot -> full 1.0
    assert score_copilot_fit({"opers": [], "groups": []}, box)["level"] == "full"

    # Potential requirement failure + unsatisfied group with owned under-req candidate
    fit = score_copilot_fit(
        {
            "opers": [{"name": "煌", "requirements": {"elite": 2, "level": 60, "potential": 3}}],
            "groups": [
                {
                    "name": "群奶",
                    "opers": [{"name": "夜莺", "requirements": {"elite": 2, "level": 40}}],
                }
            ],
        },
        box,
    )
    assert fit["level"] == "none"
    assert fit["missing"] == ["群奶"]
    assert len(fit["under_requirement"]) == 2

    # Inline dict box_ref resolves without RefStore
    ref_id, resolved = resolve_box_snapshot(
        {"own_opers": [{"name": "煌", "elite": 2, "level": 80}]}
    )
    assert ref_id == "inline" and resolved is not None and "煌" in resolved

    # Non-box ref kind rejected with SCHEMA_INVALID
    cop_rec = ref_store.put("copilot", {"stage_name": "main_01-07"})
    with pytest.raises(MaacpError) as exc_info:
        resolve_box_snapshot(cop_rec.ref, refs=ref_store)
    assert exc_info.value.code == ErrorCode.SCHEMA_INVALID
