# SPDX-License-Identifier: AGPL-3.0-only
"""Unit tests for prts.plus stage normalization and LevelIndex (P2)."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from maacp.errors import ErrorCode, MaacpError
from maacp.prts.levels import LevelIndex
from maacp.prts.models import LevelsPayload

FIXTURES_DIR = Path(__file__).resolve().parents[2] / "fixtures" / "prts"


@pytest.fixture
def level_index() -> LevelIndex:
    raw = json.loads((FIXTURES_DIR / "levels_v2.json").read_text(encoding="utf-8"))
    payload = LevelsPayload.model_validate(raw["data"])
    return LevelIndex(payload.levels, version=payload.version)


def test_canonical_1_7_normalization_collapses_challenge_twin(level_index: LevelIndex) -> None:
    res = level_index.resolve("1-7")
    assert res["status"] == "exact"
    assert res["stage"]["stage_id"] == "main_01-07"
    assert res["stage"]["code"] == "1-7"
    assert res["stage"]["name"] == "暴君"


def test_fullwidth_and_case_normalization(level_index: LevelIndex) -> None:
    res = level_index.resolve("　１－７　")
    assert res["status"] == "exact"
    assert res["stage"]["stage_id"] == "main_01-07"

    res_ce = level_index.resolve("ce-6")
    assert res_ce["status"] == "exact"
    assert res_ce["stage"]["stage_id"] == "wk_melee_6"


def test_exact_stage_id_level_id_name_and_combo(level_index: LevelIndex) -> None:
    # Exact stage_id including explicit challenge mode
    res_f = level_index.resolve("main_01-07#f#")
    assert res_f["status"] == "exact"
    assert res_f["stage"]["stage_id"] == "main_01-07#f#"

    # Exact level_id
    res_lid = level_index.resolve("obt/main/level_main_01-07")
    assert res_lid["status"] == "exact"
    assert res_lid["stage"]["stage_id"] == "main_01-07"

    # Exact name
    res_name = level_index.resolve("暴君")
    assert res_name["status"] == "exact"
    assert res_name["stage"]["stage_id"] == "main_01-07"

    # "code name" split
    res_combo = level_index.resolve("GT-1 日正当中")
    assert res_combo["status"] == "exact"
    assert res_combo["stage"]["stage_id"] == "a001_01"


def test_difficulty_disambiguation_normal_vs_tough(level_index: LevelIndex) -> None:
    # Without difficulty, 10-2 has both main_10-01 and tough_10-01 -> ambiguous
    amb = level_index.resolve("10-2")
    assert amb["status"] == "ambiguous"
    assert amb["stage"] is None
    assert {c["stage_id"] for c in amb["candidates"]} == {"main_10-01", "tough_10-01"}

    # With -NORMAL suffix or difficulty="normal" -> main_10-01
    norm1 = level_index.resolve("10-2-NORMAL")
    assert norm1["status"] == "exact"
    assert norm1["stage"]["stage_id"] == "main_10-01"

    norm2 = level_index.resolve("10-2", difficulty="normal")
    assert norm2["status"] == "exact"
    assert norm2["stage"]["stage_id"] == "main_10-01"

    # With -HARD suffix or difficulty="hard" or H-prefix -> tough_10-01
    hard1 = level_index.resolve("10-2-HARD")
    assert hard1["status"] == "exact"
    assert hard1["stage"]["stage_id"] == "tough_10-01"

    hard2 = level_index.resolve("10-2", difficulty="hard")
    assert hard2["status"] == "exact"
    assert hard2["stage"]["stage_id"] == "tough_10-01"

    hard3 = level_index.resolve("H10-2")
    assert hard3["status"] == "exact"
    assert hard3["stage"]["stage_id"] == "tough_10-01"

    # Native H-stage (H7-1) resolves directly
    h7 = level_index.resolve("H7-1")
    assert h7["status"] == "exact"
    assert h7["stage"]["stage_id"] == "hard_07-01"


def test_ambiguous_duplicate_event_code_and_fuzzy_and_not_found(level_index: LevelIndex) -> None:
    # Duplicate EX-1 across two activities
    amb = level_index.resolve("EX-1")
    assert amb["status"] == "ambiguous"
    assert amb["stage"] is None
    assert len(amb["candidates"]) == 2

    # Unique prefix fuzzy match
    fuzzy = level_index.resolve("实验原件")
    assert fuzzy["status"] == "fuzzy"
    assert fuzzy["stage"]["stage_id"] == "wk_melee_6"

    # Non-unique prefix fuzzy -> ambiguous
    fuzzy_amb = level_index.resolve("GT-")
    assert fuzzy_amb["status"] == "ambiguous"
    assert len(fuzzy_amb["candidates"]) == 2

    # Not found
    missing = level_index.resolve("NONEXISTENT-99")
    assert missing["status"] == "not_found"
    assert missing["stage"] is None
    assert missing["candidates"] == []


def test_invalid_difficulty_raises_schema_invalid(level_index: LevelIndex) -> None:
    with pytest.raises(MaacpError) as exc_info:
        level_index.resolve("1-7", difficulty="extreme")
    assert exc_info.value.code == ErrorCode.SCHEMA_INVALID
