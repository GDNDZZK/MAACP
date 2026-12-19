# SPDX-License-Identifier: AGPL-3.0-only
"""Recruit recognition Box potential overlay (`NEW` / `MAX` / current potential).

Strictly aligned with MCP_SPEC.md §5.3 (`Recruit`) and `BoxServiceProtocol`.
"""

from __future__ import annotations

from typing import Any

from maacp.box.store import BoxStore, extract_merged_box_operators
from maacp.errors import ErrorCode, MaacpError

MAX_POTENTIAL = 6


def build_box_lookup(
    payload: dict[str, Any],
) -> tuple[dict[str, dict[str, Any]], dict[str, dict[str, Any]]]:
    """Build `(by_id, by_name_norm)` lookup dictionaries from a Box snapshot payload."""
    operators = extract_merged_box_operators(payload)
    by_id: dict[str, dict[str, Any]] = {}
    by_name: dict[str, dict[str, Any]] = {}
    for op in operators:
        if op["id"]:
            by_id[op["id"]] = op
        if op["name"]:
            by_name[op["name"].casefold()] = op
    return by_id, by_name


def compute_box_status(matched: dict[str, Any] | None) -> dict[str, Any]:
    """Compute MCP_SPEC.md §5.3 `box` status dict for a single recruit candidate.

    Rules:
    - Not owned (`matched is None` or `matched["own"] is False`):
      `{"owned": False, "potential": 0, "elite": 0, "mark": "NEW"}`
    - Owned with `potential >= 6`:
      `{"owned": True, "potential": 6, "elite": elite, "mark": "MAX"}`
    - Owned with `1 <= potential < 6`:
      `{"owned": True, "potential": potential, "elite": elite, "mark": None}`
    """
    if matched is None or not matched.get("own", False):
        return {
            "owned": False,
            "potential": 0,
            "elite": 0,
            "mark": "NEW",
        }
    potential = int(matched.get("potential", 1))
    elite = int(matched.get("elite", 0))
    if potential >= MAX_POTENTIAL:
        return {
            "owned": True,
            "potential": MAX_POTENTIAL,
            "elite": elite,
            "mark": "MAX",
        }
    return {
        "owned": True,
        "potential": potential,
        "elite": elite,
        "mark": None,
    }


def format_potential_badge(box_status: dict[str, Any]) -> str:
    """Format a compact display badge: `'NEW'`, `'MAX'`, or current potential value (e.g. `'3'`)."""
    mark = box_status.get("mark")
    if isinstance(mark, str) and mark:
        return mark
    return str(box_status.get("potential", 0))


def overlay_operators_with_box(
    opers: list[dict[str, Any]],
    box_payload: dict[str, Any],
) -> list[dict[str, Any]]:
    """Return a new list of recruit operator dicts annotated with `box` potential status."""
    by_id, by_name = build_box_lookup(box_payload)
    annotated: list[dict[str, Any]] = []
    for raw_op in opers:
        op_copy = dict(raw_op)
        matched: dict[str, Any] | None = None
        op_id = raw_op.get("id")
        if isinstance(op_id, str) and op_id.strip():
            matched = by_id.get(op_id.strip())
        if matched is None:
            op_name = raw_op.get("name")
            if isinstance(op_name, str) and op_name.strip():
                matched = by_name.get(op_name.strip().casefold())
        op_copy["box"] = compute_box_status(matched)
        annotated.append(op_copy)
    return annotated


def overlay_recruit(
    box_store: BoxStore,
    opers: list[dict[str, Any]],
    *,
    box_ref: str | None = None,
    device_uuid: str | None = None,
) -> list[dict[str, Any]]:
    """Overlay Box ownership & potential status onto recruit recognition results.

    - When `box_ref` is None: resolves the latest Box for `device_uuid` (falling back
      to global latest if `device_uuid` is None). If no Box exists yet, gracefully
      returns shallow copies of `opers` with `box: None`.
    - When `box_ref` is `"latest"` or `"latest:<id>"`: resolves via `BoxStore`; if none
      exists, gracefully returns copies with `box: None`.
    - When an explicit `box_<id>` ref is passed and does not exist: raises `REF_NOT_FOUND`.
    """
    target_ref = box_ref if box_ref is not None else "latest"
    is_latest_query = target_ref == "latest" or target_ref.startswith("latest:")

    try:
        _, payload = box_store.load(target_ref, device_uuid=device_uuid)
    except MaacpError as exc:
        if exc.code == ErrorCode.REF_NOT_FOUND and is_latest_query:
            return [{**op, "box": None} for op in opers]
        raise

    return overlay_operators_with_box(opers, payload)


__all__ = [
    "MAX_POTENTIAL",
    "build_box_lookup",
    "compute_box_status",
    "format_potential_badge",
    "overlay_operators_with_box",
    "overlay_recruit",
]
