# SPDX-License-Identifier: AGPL-3.0-only
"""Stage normalization and lookup index built from ``GET /arknights/level/v2`` (P2).

Implements MCP_SPEC.md §6.3:
1. Case + NFKC full-width normalization, whitespace collapsing.
2. Exact cascade: ``stage_id`` -> ``level_id`` -> ``cat_three`` -> ``name`` ->
   ``"code name"`` split -> unique prefix fuzzy match.
3. Difficulty disambiguation (``-NORMAL`` / ``-HARD`` / ``difficulty`` arg /
   ``H`` prefix / ``tough_*`` vs ``main_*``).
4. Challenge-mode ``#f#`` twin collapsing when no explicit hard difficulty is
   requested so canonical queries like ``1-7`` resolve cleanly to ``main_01-07``.
5. Ambiguous multi-candidate detection (same-code reruns, normal vs tough).
"""

from __future__ import annotations

import re
import unicodedata
from collections.abc import Iterable
from typing import Any, Literal

from maacp.errors import ErrorCode, MaacpError
from maacp.prts.models import LevelEntry

Difficulty = Literal["normal", "hard"]
NormalizationStatus = Literal["exact", "fuzzy", "ambiguous", "not_found"]

_MODE_SUFFIX_RE = re.compile(r"\((?:标准|磨难|剧情|突袭|险地)\)$")
_EXPLICIT_DIFF_SUFFIX_RE = re.compile(r"-(normal|hard)$", re.IGNORECASE)
_H_PREFIX_CODE_RE = re.compile(r"^h\d+-\d+$", re.IGNORECASE)


def normalize_query_text(raw: str) -> str:
    """Apply NFKC full-width normalization and collapse whitespace."""
    nfkc = unicodedata.normalize("NFKC", raw)
    return " ".join(nfkc.strip().split())


def _base_code(cat_three: str) -> str:
    """Strip mode parentheticals like ``(磨难)`` or ``(标准)`` from ``cat_three``."""
    norm = normalize_query_text(cat_three)
    return _MODE_SUFFIX_RE.sub("", norm).strip()


def _is_hard_entry(entry: LevelEntry) -> bool:
    sid = entry.stage_id.lower()
    if sid.startswith("tough_") or sid.startswith("hard_") or sid.endswith("#f#"):
        return True
    norm_code = normalize_query_text(entry.cat_three)
    return "磨难" in norm_code or "突袭" in norm_code


def _is_tough_entry(entry: LevelEntry) -> bool:
    sid = entry.stage_id.lower()
    return sid.startswith("tough_") or "磨难" in normalize_query_text(entry.cat_three)


def _collapse_challenge_twins(entries: list[LevelEntry]) -> list[LevelEntry]:
    """Drop ``<stage_id>#f#`` when its base ``<stage_id>`` is also in ``entries``."""
    present_ids = {e.stage_id.lower() for e in entries}
    collapsed: list[LevelEntry] = []
    for entry in entries:
        sid_lower = entry.stage_id.lower()
        if sid_lower.endswith("#f#") and sid_lower[:-3] in present_ids:
            continue
        collapsed.append(entry)
    return collapsed


def _dedupe_entries(entries: Iterable[LevelEntry]) -> list[LevelEntry]:
    seen: set[str] = set()
    out: list[LevelEntry] = []
    for entry in entries:
        key = entry.stage_id.lower()
        if key not in seen:
            seen.add(key)
            out.append(entry)
    return out


class LevelIndex:
    """In-memory stage index for canonical ``stage_id`` normalization (P2)."""

    def __init__(self, levels: Iterable[LevelEntry], *, version: str = "") -> None:
        self._version: str = version
        self._levels: list[LevelEntry] = list(levels)

        self._by_stage_id: dict[str, LevelEntry] = {}
        self._by_level_id: dict[str, list[LevelEntry]] = {}
        self._by_cat_three: dict[str, list[LevelEntry]] = {}
        self._by_base_code: dict[str, list[LevelEntry]] = {}
        self._by_name: dict[str, list[LevelEntry]] = {}

        for entry in self._levels:
            sid_key = normalize_query_text(entry.stage_id).lower()
            if sid_key:
                self._by_stage_id[sid_key] = entry

            lid_key = normalize_query_text(entry.level_id).lower()
            if lid_key:
                self._by_level_id.setdefault(lid_key, []).append(entry)

            c3_key = normalize_query_text(entry.cat_three).lower()
            if c3_key:
                self._by_cat_three.setdefault(c3_key, []).append(entry)
                base_key = _base_code(entry.cat_three).lower()
                if base_key and base_key != c3_key:
                    self._by_base_code.setdefault(base_key, []).append(entry)

            name_key = normalize_query_text(entry.name).lower()
            if name_key:
                self._by_name.setdefault(name_key, []).append(entry)

    @property
    def version(self) -> str:
        return self._version

    @property
    def levels(self) -> list[LevelEntry]:
        return self._levels

    def __len__(self) -> int:
        return len(self._levels)

    def lookup_by_stage_id(self, stage_id: str) -> LevelEntry | None:
        """Fast lookup of stage metadata by canonical ``stage_id``."""
        key = normalize_query_text(stage_id).lower()
        return self._by_stage_id.get(key)

    def resolve(
        self,
        query: str,
        *,
        difficulty: str | None = None,
        limit: int = 10,
    ) -> dict[str, Any]:
        """Normalize a user stage query into canonical ``stage_id`` metadata.

        Returns:
            ``{"status": "exact"|"fuzzy"|"ambiguous"|"not_found",
              "stage": {...}|None, "candidates": [...]}``
        """
        if difficulty is not None and difficulty not in {"normal", "hard"}:
            raise MaacpError(
                ErrorCode.SCHEMA_INVALID,
                f"Invalid difficulty {difficulty!r}; expected 'normal' or 'hard'",
                details={"difficulty": difficulty},
            )
        if limit <= 0:
            raise MaacpError(
                ErrorCode.SCHEMA_INVALID,
                f"limit must be positive, got {limit}",
                details={"limit": limit},
            )

        norm = normalize_query_text(query)
        if not norm:
            return {"status": "not_found", "stage": None, "candidates": []}

        eff_difficulty: Difficulty | None = difficulty  # type: ignore[assignment]
        core_query = norm

        # Extract trailing -NORMAL / -HARD suffix when present
        suffix_match = _EXPLICIT_DIFF_SUFFIX_RE.search(core_query)
        if suffix_match:
            suffix_diff = suffix_match.group(1).lower()
            if eff_difficulty is None:
                eff_difficulty = "hard" if suffix_diff == "hard" else "normal"
            core_query = core_query[: suffix_match.start()].strip()

        q_lower = core_query.lower()

        # 1. Exact stage_id match (highest priority; bypasses twin collapsing if explicit)
        if exact_sid := self._by_stage_id.get(q_lower):
            return {
                "status": "exact",
                "stage": exact_sid.to_stage_dict(),
                "candidates": [exact_sid.to_stage_dict()],
            }

        # 2. Exact level_id match
        if lid_hits := self._by_level_id.get(q_lower):
            return self._finalize(
                lid_hits, base_status="exact", difficulty=eff_difficulty, limit=limit
            )

        # 3. Exact cat_three match (also merge base-code stripped variants like 10-2(磨难))
        c3_hits: list[LevelEntry] = []
        if q_lower in self._by_cat_three:
            c3_hits.extend(self._by_cat_three[q_lower])
        if q_lower in self._by_base_code:
            c3_hits.extend(self._by_base_code[q_lower])
        if c3_hits:
            return self._finalize(
                _dedupe_entries(c3_hits),
                base_status="exact",
                difficulty=eff_difficulty,
                limit=limit,
            )

        # Handle H-prefix hard queries when user passes e.g. "H10-2" referring to tough_10-01
        if _H_PREFIX_CODE_RE.match(core_query):
            without_h = q_lower[1:]
            tough_hits: list[LevelEntry] = []
            buckets = (
                self._by_cat_three.get(without_h, []),
                self._by_base_code.get(without_h, []),
            )
            for bucket in buckets:
                tough_hits.extend(e for e in bucket if _is_tough_entry(e))
            if tough_hits:
                return self._finalize(
                    _dedupe_entries(tough_hits),
                    base_status="exact",
                    difficulty="hard",
                    limit=limit,
                )

        # 4. Exact name match
        if name_hits := self._by_name.get(q_lower):
            return self._finalize(
                name_hits, base_status="exact", difficulty=eff_difficulty, limit=limit
            )

        # 5. "code name" split match
        if " " in core_query:
            parts = core_query.split(" ", 1)
            code_part = parts[0].strip().lower()
            name_part = parts[1].strip().lower()
            combo_hits = [
                e
                for e in self._levels
                if (
                    normalize_query_text(e.cat_three).lower() == code_part
                    or _base_code(e.cat_three).lower() == code_part
                )
                and normalize_query_text(e.name).lower() == name_part
            ]
            if combo_hits:
                return self._finalize(
                    _dedupe_entries(combo_hits),
                    base_status="exact",
                    difficulty=eff_difficulty,
                    limit=limit,
                )

        # 6. Prefix fuzzy match (unique -> fuzzy, multiple -> ambiguous)
        fuzzy_hits: list[LevelEntry] = []
        for entry in self._levels:
            c3_norm = normalize_query_text(entry.cat_three).lower()
            name_norm = normalize_query_text(entry.name).lower()
            sid_norm = normalize_query_text(entry.stage_id).lower()
            if (
                c3_norm.startswith(q_lower)
                or name_norm.startswith(q_lower)
                or sid_norm.startswith(q_lower)
            ):
                fuzzy_hits.append(entry)

        if fuzzy_hits:
            return self._finalize(
                _dedupe_entries(fuzzy_hits),
                base_status="fuzzy",
                difficulty=eff_difficulty,
                limit=limit,
            )

        return {"status": "not_found", "stage": None, "candidates": []}

    def _finalize(
        self,
        candidates: list[LevelEntry],
        *,
        base_status: Literal["exact", "fuzzy"],
        difficulty: Difficulty | None,
        limit: int,
    ) -> dict[str, Any]:
        filtered = list(candidates)

        if difficulty == "normal":
            main_only = [
                e
                for e in filtered
                if e.stage_id.lower().startswith("main_")
                and not e.stage_id.lower().endswith("#f#")
            ]
            if main_only:
                filtered = main_only
            else:
                non_hard = [e for e in filtered if not _is_hard_entry(e)]
                if non_hard:
                    filtered = non_hard
        elif difficulty == "hard":
            tough_only = [e for e in filtered if _is_tough_entry(e)]
            if tough_only:
                filtered = tough_only
            else:
                hard_only = [e for e in filtered if _is_hard_entry(e)]
                if hard_only:
                    filtered = hard_only
        else:
            # No explicit difficulty: collapse `#f#` challenge-mode twins of the same stage
            filtered = _collapse_challenge_twins(filtered)

        if len(filtered) == 1:
            stage = filtered[0].to_stage_dict()
            return {
                "status": base_status,
                "stage": stage,
                "candidates": [stage],
            }

        if len(filtered) > 1:
            return {
                "status": "ambiguous",
                "stage": None,
                "candidates": [e.to_stage_dict() for e in filtered[:limit]],
            }

        return {"status": "not_found", "stage": None, "candidates": []}


__all__ = [
    "Difficulty",
    "LevelIndex",
    "NormalizationStatus",
    "normalize_query_text",
]
