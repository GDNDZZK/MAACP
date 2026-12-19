# SPDX-License-Identifier: AGPL-3.0-only
"""OperBox snapshot matching, fit scoring, ranking, and recommendation gaps.

Strictly aligned with MCP_SPEC.md §6.6:
- Verifies ``owned``, ``elite`` (``-1`` = unconstrained), ``level`` (when in the
  same elite stage; higher elite satisfies lower elite level), and ``potential``.
- OperBox does not report skill mastery or equipped module, so any operator
  requiring ``skill_level`` or ``module`` is flagged in ``unverifiable[]`` and
  reflected in ``confidence``.
- Evaluates substitutable ``groups[]`` by choosing the highest-trained matching
  member (ordered by ``elite`` desc, ``level`` desc, ``potential`` desc).
- Classifies fit level as ``full``, ``one_missing`` (usable with a support unit),
  ``partial``, or ``none``.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import Any, Literal

from maacp.errors import ErrorCode, MaacpError
from maacp.prts.models import CopilotContent
from maacp.store.refs import RefStore

FitLevel = Literal["full", "one_missing", "partial", "none"]
FitConfidence = Literal["high", "medium", "low"]

FIT_LEVEL_RANK: dict[str, int] = {
    "full": 3,
    "one_missing": 2,
    "partial": 1,
    "none": 0,
}

CONFIDENCE_NOTE_HIGH = "OperBox 已完整校验干员拥有状态、精英化、等级与潜能要求。"
CONFIDENCE_NOTE_UNVERIFIABLE = (
    "OperBox 仅能校验拥有/精英化/等级/潜能；部分干员的技能专精或模组要求无法通过 Box 完全验证。"
)


@dataclass(frozen=True, slots=True)
class BoxOperator:
    """Normalized owned operator entry extracted from an OperBox snapshot."""

    name: str
    elite: int = 0
    level: int = 1
    potential: int = 1
    rarity: int = 0
    id: str = ""


def parse_box_snapshot(payload: Any) -> dict[str, BoxOperator]:
    """Extract a ``{operator_name: BoxOperator}`` mapping from an OperBox payload.

    Accepts:
    - ``{"own_opers": [...]}`` (standard MAACP / MaaCore OperBox snapshot)
    - ``{"all_opers": [...]}`` (filters entries with ``own=True``)
    - A direct list of operator dicts
    - A dict already keyed by operator name
    """
    if not payload:
        return {}

    raw_items: list[dict[str, Any]] = []
    if isinstance(payload, list):
        raw_items = [x for x in payload if isinstance(x, dict)]
    elif isinstance(payload, dict):
        if isinstance(payload.get("own_opers"), list):
            raw_items = [x for x in payload["own_opers"] if isinstance(x, dict)]
        elif isinstance(payload.get("all_opers"), list):
            raw_items = [
                x for x in payload["all_opers"] if isinstance(x, dict) and x.get("own", False)
            ]
        elif isinstance(payload.get("items"), list):
            raw_items = [
                x for x in payload["items"] if isinstance(x, dict) and x.get("own", True)
            ]
        else:
            # Possibly already keyed by operator name
            for key, val in payload.items():
                if (
                    isinstance(val, dict)
                    and ("elite" in val or "level" in val or "own" in val)
                    and val.get("own", True)
                ):
                    entry = dict(val)
                    entry.setdefault("name", str(key))
                    raw_items.append(entry)
    box_map: dict[str, BoxOperator] = {}
    for item in raw_items:
        if item.get("own") is False:
            continue
        name = str(item.get("name") or "").strip()
        if not name:
            continue
        op = BoxOperator(
            name=name,
            elite=_safe_int(item.get("elite"), default=0),
            level=_safe_int(item.get("level"), default=1),
            potential=_safe_int(item.get("potential"), default=1),
            rarity=_safe_int(item.get("rarity"), default=0),
            id=str(item.get("id") or ""),
        )
        prev = box_map.get(name)
        if prev is None or (op.elite, op.level, op.potential) > (
            prev.elite,
            prev.level,
            prev.potential,
        ):
            box_map[name] = op
    return box_map


def resolve_box_snapshot(
    box_ref: str | Mapping[str, Any] | None,
    *,
    refs: RefStore | None = None,
    device_uuid_resolver: Callable[[str], str | None] | None = None,
) -> tuple[str | None, dict[str, BoxOperator] | None]:
    """Resolve ``box_ref`` (``box_...``, ``latest``, ``latest:<instance_id>``, or dict).

    Returns:
        ``(resolved_ref_id, box_map)`` or ``(None, None)`` when ``box_ref is None``.
    """
    if box_ref is None:
        return None, None

    if isinstance(box_ref, Mapping):
        return "inline", parse_box_snapshot(dict(box_ref))

    ref_str = str(box_ref).strip()
    if not ref_str:
        return None, None

    if refs is None:
        raise MaacpError(
            ErrorCode.REF_NOT_FOUND,
            f"Cannot resolve box_ref {ref_str!r}: RefStore is not configured",
            details={"box_ref": ref_str},
        )

    if ref_str == "latest":
        latest = refs.get_latest("box")
        if latest is None:
            raise MaacpError(
                ErrorCode.REF_NOT_FOUND,
                "No OperBox snapshot found in RefStore",
                details={"box_ref": ref_str},
                hint="Run an OperBox task first to capture an operator box snapshot.",
            )
        record, payload = latest
        return record.ref, parse_box_snapshot(payload)

    if ref_str.startswith("latest:"):
        target = ref_str.split(":", 1)[1].strip()
        if not target:
            raise MaacpError(
                ErrorCode.SCHEMA_INVALID,
                "box_ref 'latest:<instance_id>' requires a non-empty instance or device identifier",
                details={"box_ref": ref_str},
            )
        device_uuid = device_uuid_resolver(target) if device_uuid_resolver else None
        latest = refs.get_latest("box", device_uuid=device_uuid or target)
        if latest is None:
            # Fallback: scan box refs matching meta.instance_id == target
            for rec in refs.list(kind="box", limit=50):
                if rec.meta.get("instance_id") == target or rec.device_uuid == target:
                    _, payload = refs.get(rec.ref)
                    return rec.ref, parse_box_snapshot(payload)
            raise MaacpError(
                ErrorCode.REF_NOT_FOUND,
                f"No OperBox snapshot found for {target!r}",
                details={"box_ref": ref_str, "target": target},
            )
        record, payload = latest
        return record.ref, parse_box_snapshot(payload)

    record, payload = refs.get(ref_str)
    if record.kind != "box":
        raise MaacpError(
            ErrorCode.SCHEMA_INVALID,
            f"Reference {ref_str!r} is kind {record.kind!r}, expected 'box'",
            details={"box_ref": ref_str, "kind": record.kind},
        )
    return record.ref, parse_box_snapshot(payload)


def _extract_requirements(oper: Any) -> dict[str, int | None]:
    req_obj: Any = None
    if isinstance(oper, Mapping):
        req_obj = oper.get("requirements")
    else:
        req_obj = getattr(oper, "requirements", None)

    if req_obj is None:
        return {}
    if isinstance(req_obj, Mapping):
        return {
            k: _optional_int(req_obj.get(k))
            for k in ("elite", "level", "skill_level", "module", "module_level", "potential")
        }
    return {
        k: _optional_int(getattr(req_obj, k, None))
        for k in ("elite", "level", "skill_level", "module", "module_level", "potential")
    }


def _oper_name(oper: Any) -> str:
    if isinstance(oper, str):
        return oper.strip()
    if isinstance(oper, Mapping):
        return str(oper.get("name") or "").strip()
    return str(getattr(oper, "name", "") or "").strip()


def _check_single_operator(
    oper: Any,
    box: Mapping[str, BoxOperator],
) -> tuple[bool, bool, dict[str, Any] | None, list[str], BoxOperator | None]:
    """Evaluate one operator requirement against ``box``.

    Returns:
        ``(satisfied, owned, under_req_info, unverifiable_tags, box_oper)``
    """
    name = _oper_name(oper)
    if not name:
        return True, True, None, [], None

    box_op = box.get(name)
    if box_op is None:
        return False, False, None, [], None

    reqs = _extract_requirements(oper)
    unverifiable: list[str] = []

    req_skill_level = reqs.get("skill_level")
    if req_skill_level is not None and req_skill_level > 0:
        unverifiable.append(f"{name}:skill_level")

    req_module = reqs.get("module")
    req_module_level = reqs.get("module_level")
    if (req_module is not None and req_module >= 0) or (
        req_module_level is not None and req_module_level > 0
    ):
        unverifiable.append(f"{name}:module")

    need: dict[str, int] = {}
    have: dict[str, int] = {}
    failed = False

    req_elite = reqs.get("elite")
    if req_elite is not None and req_elite >= 0 and box_op.elite < req_elite:
        failed = True
        need["elite"] = req_elite
        have["elite"] = box_op.elite

    req_level = reqs.get("level")
    if req_level is not None and req_level > 0:
        # Level requirement applies when at the same elite stage (or elite unconstrained);
        # a higher elite stage strictly exceeds lower-elite level requirements.
        same_or_unconstrained_elite = (
            req_elite is None or req_elite < 0 or box_op.elite == req_elite
        )
        if same_or_unconstrained_elite and box_op.level < req_level:
            failed = True
            need["level"] = req_level
            have["level"] = box_op.level

    req_potential = reqs.get("potential")
    if req_potential is not None and req_potential > 0 and box_op.potential < req_potential:
        failed = True
        need["potential"] = req_potential
        have["potential"] = box_op.potential

    if failed:
        return (
            False,
            True,
            {"name": name, "have": have, "need": need},
            unverifiable,
            box_op,
        )

    return True, True, None, unverifiable, box_op


def score_copilot_fit(
    content: CopilotContent | Mapping[str, Any],
    box: Mapping[str, BoxOperator],
) -> dict[str, Any]:
    """Compute Box match score, missing operators, group resolution, and confidence."""
    if isinstance(content, CopilotContent):
        opers: list[Any] = list(content.opers)
        groups: list[Any] = list(content.groups)
    else:
        raw_opers = content.get("opers")
        raw_groups = content.get("groups")
        opers = list(raw_opers) if isinstance(raw_opers, list) else []
        groups = list(raw_groups) if isinstance(raw_groups, list) else []

    missing: list[str] = []
    under_requirement: list[dict[str, Any]] = []
    unverifiable: list[str] = []
    groups_resolved: dict[str, str] = {}

    total_slots = 0
    satisfied_slots = 0
    unverifiable_slots = 0

    for oper in opers:
        name = _oper_name(oper)
        if not name:
            continue
        total_slots += 1
        satisfied, owned, under_info, op_unverifiable, _ = _check_single_operator(oper, box)
        if op_unverifiable:
            unverifiable.extend(op_unverifiable)
            unverifiable_slots += 1
        if satisfied:
            satisfied_slots += 1
        elif not owned:
            missing.append(name)
        elif under_info is not None:
            under_requirement.append(under_info)

    for grp in groups:
        if isinstance(grp, Mapping):
            grp_name = str(grp.get("name") or "").strip() or "group"
            members = grp.get("opers") if isinstance(grp.get("opers"), list) else []
        else:
            grp_name = str(getattr(grp, "name", "") or "").strip() or "group"
            members = list(getattr(grp, "opers", []) or [])

        if not members:
            continue
        total_slots += 1

        passing: list[tuple[BoxOperator, list[str]]] = []
        owned_under: list[dict[str, Any]] = []
        for member in members:
            sat, owned, under_info, m_unver, box_op = _check_single_operator(member, box)
            if sat and box_op is not None:
                passing.append((box_op, m_unver))
            elif owned and under_info is not None:
                owned_under.append(under_info)

        if passing:
            passing.sort(
                key=lambda item: (item[0].elite, item[0].level, item[0].potential),
                reverse=True,
            )
            chosen_op, chosen_unver = passing[0]
            groups_resolved[grp_name] = chosen_op.name
            if chosen_unver:
                unverifiable.extend(chosen_unver)
                unverifiable_slots += 1
            satisfied_slots += 1
        else:
            missing.append(grp_name)
            if owned_under:
                under_requirement.append({"group": grp_name, "candidates": owned_under})

    unsatisfied_slots = total_slots - satisfied_slots
    if total_slots == 0:
        score = 1.0
        level: FitLevel = "full"
    else:
        score = round(satisfied_slots / total_slots, 4)
        if unsatisfied_slots == 0:
            level = "full"
        elif unsatisfied_slots == 1:
            level = "one_missing"
        elif satisfied_slots > 0:
            level = "partial"
        else:
            level = "none"

    deduped_unver = list(dict.fromkeys(unverifiable))
    if not deduped_unver:
        confidence: FitConfidence = "high"
        confidence_note = CONFIDENCE_NOTE_HIGH
    elif total_slots > 0 and (unverifiable_slots / total_slots) > 0.5:
        confidence = "low"
        confidence_note = CONFIDENCE_NOTE_UNVERIFIABLE
    else:
        confidence = "medium"
        confidence_note = CONFIDENCE_NOTE_UNVERIFIABLE

    return {
        "level": level,
        "score": score,
        "confidence": confidence,
        "confidence_note": confidence_note,
        "missing": missing,
        "under_requirement": under_requirement,
        "unverifiable": deduped_unver,
        "groups_resolved": groups_resolved,
    }


def rank_copilot_cards(cards: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Sort candidate copilot cards per MCP_SPEC.md §6.6.

    Order: fit level desc -> fit score desc -> rating_level desc ->
    hot_score desc -> views desc.
    """

    def _sort_key(card: dict[str, Any]) -> tuple[int, float, int, float, int]:
        fit = card.get("fit") or {}
        stats = card.get("stats") or {}
        return (
            FIT_LEVEL_RANK.get(str(fit.get("level") or "none"), 0),
            float(fit.get("score") or 0.0),
            int(stats.get("rating_level") or 0),
            float(stats.get("hot_score") or 0.0),
            int(stats.get("views") or 0),
        )

    return sorted(cards, key=_sort_key, reverse=True)


def compute_recommendation_box_gap(
    operator_name: str,
    branches: list[dict[str, Any]],
    box: Mapping[str, BoxOperator],
) -> dict[str, Any]:
    """Compare an operator's Box state against its primary recommended training target."""
    target_elite = 2
    target_level = 60
    if branches and isinstance(branches[0], Mapping):
        target = branches[0].get("target")
        if isinstance(target, Mapping):
            target_elite = _safe_int(target.get("elite"), default=2)
            target_level = _safe_int(target.get("level"), default=1)

    op = box.get(operator_name)
    if op is None:
        return {
            "owned": False,
            "elite": 0,
            "level": 0,
            "potential": 0,
            "gap": {"elite": target_elite, "level": target_level},
        }

    elite_gap = max(0, target_elite - op.elite)
    if op.elite > target_elite:
        level_gap = 0
    elif op.elite == target_elite:
        level_gap = max(0, target_level - op.level)
    else:
        level_gap = target_level

    return {
        "owned": True,
        "elite": op.elite,
        "level": op.level,
        "potential": op.potential,
        "gap": {"elite": elite_gap, "level": level_gap},
    }


def _safe_int(value: Any, *, default: int = 0) -> int:
    if value is None or isinstance(value, bool):
        return default
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def _optional_int(value: Any) -> int | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


__all__ = [
    "CONFIDENCE_NOTE_HIGH",
    "CONFIDENCE_NOTE_UNVERIFIABLE",
    "FIT_LEVEL_RANK",
    "BoxOperator",
    "FitConfidence",
    "FitLevel",
    "compute_recommendation_box_gap",
    "parse_box_snapshot",
    "rank_copilot_cards",
    "resolve_box_snapshot",
    "score_copilot_fit",
]
