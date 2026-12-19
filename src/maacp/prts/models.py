# SPDX-License-Identifier: AGPL-3.0-only
"""Pydantic models for prts.plus upstream API payloads and content decoding (P3).

Uses ``extra="ignore"`` on upstream models so newly added backend fields never
break deserialization, while strictly typing all fields consumed by MAACP.
"""

from __future__ import annotations

import json
from typing import Any

from pydantic import BaseModel, ConfigDict, Field, ValidationError


class _UpstreamModel(BaseModel):
    model_config = ConfigDict(extra="ignore")


class PrtsEnvelope(_UpstreamModel):
    """Standard outer JSON envelope returned by all prts.maa.plus endpoints (P1)."""

    status_code: int
    message: str | None = None
    data: Any = None


class LevelEntry(_UpstreamModel):
    """Single stage entry from ``GET /arknights/level/v2``."""

    level_id: str = ""
    stage_id: str = ""
    cat_one: str = ""
    cat_two: str = ""
    cat_three: str = ""
    name: str = ""

    def to_stage_dict(self) -> dict[str, str]:
        return {
            "stage_id": self.stage_id,
            "level_id": self.level_id,
            "code": self.cat_three,
            "name": self.name,
            "cat_one": self.cat_one,
            "cat_two": self.cat_two,
        }

    def to_brief_stage_dict(self) -> dict[str, str]:
        return {
            "stage_id": self.stage_id,
            "code": self.cat_three,
            "name": self.name,
        }


class LevelsPayload(_UpstreamModel):
    """Data section of ``GET /arknights/level/v2``."""

    version: str = ""
    levels: list[LevelEntry] = Field(default_factory=list)


class CopilotOperRequirements(_UpstreamModel):
    """Optional training requirements attached to an operator in a copilot."""

    elite: int | None = None
    level: int | None = None
    skill_level: int | None = None
    module: int | None = None
    module_level: int | None = None
    potential: int | None = None

    def to_compact_dict(self) -> dict[str, int]:
        out: dict[str, int] = {}
        for field_name in ("elite", "level", "skill_level", "module", "module_level", "potential"):
            val = getattr(self, field_name)
            if val is not None:
                out[field_name] = val
        return out


class CopilotOper(_UpstreamModel):
    """Operator entry inside ``content.opers`` or ``content.groups[].opers``."""

    name: str = ""
    role: str | None = None
    skill: int | None = None
    skill_usage: int | None = None
    skill_times: int | None = None
    requirements: CopilotOperRequirements | None = None


class CopilotGroup(_UpstreamModel):
    """Substitutable operator group inside ``content.groups``."""

    name: str = ""
    opers: list[CopilotOper] = Field(default_factory=list)


class CopilotDoc(_UpstreamModel):
    """Author-controlled title and details inside ``content.doc``."""

    title: str = ""
    details: str = ""
    title_color: str | None = None
    details_color: str | None = None


class CopilotContent(_UpstreamModel):
    """Secondary-decoded JSON payload from ``data.content`` (P3).

    Note: ``GET /copilot/query`` omits ``actions``; only ``GET /copilot/get/{id}``
    includes the full ``actions`` array.
    """

    version: int | None = None
    stage_name: str = ""
    difficulty: int | None = None
    minimum_required: str = ""
    doc: CopilotDoc = Field(default_factory=CopilotDoc)
    opers: list[CopilotOper] = Field(default_factory=list)
    groups: list[CopilotGroup] = Field(default_factory=list)
    actions: list[dict[str, Any]] | None = None


class RawCopilotItem(_UpstreamModel):
    """Raw copilot record returned by ``/copilot/query`` or ``/copilot/get/{id}``."""

    id: int
    type: str = "PRTS"
    upload_time: str = ""
    uploader_id: str | int = ""
    uploader: str = ""
    views: int = 0
    hot_score: float = 0.0
    available: bool = True
    rating_level: int = 0
    not_enough_rating: bool = True
    rating_ratio: float = 0.0
    rating_type: int = 0
    comments_count: int = 0
    content: str | dict[str, Any] = ""
    like: int = 0
    dislike: int = 0
    comment_status: str = ""
    status: str = ""


class PaginatedData(_UpstreamModel):
    """Paginated list container inside ``data`` for query endpoints."""

    has_next: bool = False
    page: int = 1
    total: int = 0
    data: list[dict[str, Any]] = Field(default_factory=list)


class RawSetItem(_UpstreamModel):
    """Raw operation-set record returned by ``POST /set/query`` or ``GET /set/get``."""

    id: int
    name: str = ""
    description: str = ""
    creator_id: str | int = ""
    creator: str = ""
    status: str = ""
    create_time: str = ""
    update_time: str = ""
    copilot_ids: list[int] = Field(default_factory=list)


class RawSubComment(_UpstreamModel):
    """Nested reply entry inside ``sub_comments_infos``."""

    comment_id: int | str = 0
    uploader: str = ""
    uploader_id: str | int = ""
    message: str = ""
    upload_time: str = ""
    like: int = 0
    dislike: int = 0
    from_comment_id: int | str | None = None
    main_comment_id: int | str | None = None
    deleted: bool = False


class RawCommentItem(_UpstreamModel):
    """Top-level comment record returned by ``GET /comments/query``."""

    comment_id: int | str = 0
    uploader: str = ""
    uploader_id: str | int = ""
    message: str = ""
    upload_time: str = ""
    like: int = 0
    dislike: int = 0
    topping: bool = False
    sub_comments_infos: list[RawSubComment] = Field(default_factory=list)


class RawUserInfo(_UpstreamModel):
    """User profile returned by ``GET /user/info`` or ``GET /user/search``."""

    id: str | int = ""
    user_name: str = ""
    activated: bool = False
    following_count: int = 0
    fans_count: int = 0
    special_follow: bool = False


class RawRecommendationStage(_UpstreamModel):
    """Stage metadata item inside ``/copilot/recommendations`` ``data.stages``."""

    id: str = ""
    name: str = ""
    category: str = ""
    activity: str = ""


class RawRecommendationSource(_UpstreamModel):
    """Copilot source reference inside a recommendation item (V9)."""

    id: int = 0
    title: str = ""
    stage_id: str = ""
    first_published_at: str = ""
    likes: int = 0
    dislikes: int = 0
    views: int = 0
    quality: float = 0.0
    alternative: bool = False


class RawRecommendationItem(_UpstreamModel):
    """Single operator recommendation entry from ``GET /copilot/recommendations``."""

    operator: dict[str, Any] = Field(default_factory=dict)
    score: float = 0.0
    stage_count: int = 0
    family_count: int = 0
    recent_stage_count: int = 0
    recent_family_count: int = 0
    status: str = ""
    branches: list[dict[str, Any]] = Field(default_factory=list)
    sources: list[dict[str, Any]] | None = None


class RawRecommendationsPayload(_UpstreamModel):
    """Data section of ``GET /copilot/recommendations``."""

    generated_at: str = ""
    algorithm_version: int | str = 0
    operation_count: int = 0
    family_count: int = 0
    invalid_count: int = 0
    categories: list[str] = Field(default_factory=list)
    activities: list[str] = Field(default_factory=list)
    stages: list[RawRecommendationStage] = Field(default_factory=list)
    recommendations: list[RawRecommendationItem] = Field(default_factory=list)


def _coerce_oper_list(raw_opers: Any) -> list[dict[str, Any]]:
    """Normalize ``opers`` entries (handles strings or dicts defensively)."""
    if not isinstance(raw_opers, list):
        return []
    normalized: list[dict[str, Any]] = []
    for entry in raw_opers:
        if isinstance(entry, dict):
            normalized.append(entry)
        elif isinstance(entry, str) and entry.strip():
            normalized.append({"name": entry.strip()})
    return normalized


def parse_copilot_content(
    raw_content: str | dict[str, Any] | None,
) -> tuple[dict[str, Any] | None, CopilotContent | None, bool]:
    """Decode and parse ``data.content`` (P3) without crashing on malformed JSON.

    Returns:
        ``(raw_dict, parsed_model, content_invalid)`` where ``content_invalid``
        is ``True`` whenever ``raw_content`` is missing, invalid JSON, not a
        JSON object, or fails model coercion.
    """
    decoded: Any
    if isinstance(raw_content, dict):
        decoded = raw_content
    elif isinstance(raw_content, str):
        stripped = raw_content.strip()
        if not stripped:
            return None, None, True
        try:
            decoded = json.loads(stripped)
        except json.JSONDecodeError:
            return None, None, True
    else:
        return None, None, True

    if not isinstance(decoded, dict):
        return None, None, True

    # Defensively normalize `doc`, `opers`, `groups` so minor upstream quirks don't crash
    coerced = dict(decoded)
    if not isinstance(coerced.get("doc"), dict):
        coerced["doc"] = {}
    if "opers" in coerced:
        coerced["opers"] = _coerce_oper_list(coerced.get("opers"))
    if isinstance(coerced.get("groups"), list):
        clean_groups: list[dict[str, Any]] = []
        for grp in coerced["groups"]:
            if isinstance(grp, dict):
                g_copy = dict(grp)
                g_copy["opers"] = _coerce_oper_list(g_copy.get("opers"))
                clean_groups.append(g_copy)
        coerced["groups"] = clean_groups
    elif "groups" in coerced:
        coerced["groups"] = []

    if "actions" in coerced and coerced["actions"] is not None:
        if not isinstance(coerced["actions"], list):
            coerced["actions"] = None
        else:
            coerced["actions"] = [a for a in coerced["actions"] if isinstance(a, dict)]

    try:
        model = CopilotContent.model_validate(coerced)
    except ValidationError:
        return None, None, True

    return decoded, model, False


__all__ = [
    "CopilotContent",
    "CopilotDoc",
    "CopilotGroup",
    "CopilotOper",
    "CopilotOperRequirements",
    "LevelEntry",
    "LevelsPayload",
    "PaginatedData",
    "PrtsEnvelope",
    "RawCommentItem",
    "RawCopilotItem",
    "RawRecommendationItem",
    "RawRecommendationSource",
    "RawRecommendationStage",
    "RawRecommendationsPayload",
    "RawSetItem",
    "RawSubComment",
    "RawUserInfo",
    "parse_copilot_content",
]
