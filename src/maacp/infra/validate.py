# SPDX-License-Identifier: AGPL-3.0-only
"""Infrastructure schedule JSON Schema + semantic validator (`infra_validate`, MCP_SPEC.md §8)."""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any

from jsonschema import Draft7Validator

from maacp.errors import ErrorCode, MaacpError, WarningCode, WarningDict, make_warning
from maacp.gamedata.battle_data import BattleDataIndex, load_battle_data
from maacp.paths import Paths
from maacp.store.refs import RefStore
from maacp.vendor import vendor_schema_path

VALID_FACILITIES: frozenset[str] = frozenset(
    {
        "control",
        "meeting",
        "hire",
        "training",
        "recycle",
        "manufacture",
        "trading",
        "power",
        "dormitory",
    }
)

VALID_DRONE_ROOMS: frozenset[str] = frozenset({"trading", "manufacture"})

_TIME_HHMM_RE = re.compile(r"^([0-1]?[0-9]|2[0-3]):([0-5][0-9])$")


def _json_pointer(path_parts: Any) -> str:
    parts = [str(p).replace("~", "~0").replace("/", "~1") for p in path_parts]
    return "/" + "/".join(parts) if parts else ""


def load_infra_schema(paths: Paths | None = None) -> dict[str, Any]:
    """Load `maa-infra.schema.json` from installed Core schemas, falling back to vendored copy."""
    if paths is not None and paths.core_current_json.is_file():
        try:
            meta = json.loads(paths.core_current_json.read_text(encoding="utf-8"))
            tag = meta.get("tag") if isinstance(meta, dict) else None
            if isinstance(tag, str) and tag.strip():
                candidate = paths.core_version_schemas_dir(tag.strip()) / "maa-infra.schema.json"
                if candidate.is_file():
                    return json.loads(candidate.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            pass

    vendored = vendor_schema_path("maa-infra.schema.json")
    return json.loads(vendored.read_text(encoding="utf-8"))


def _parse_hhmm_minutes(value: Any) -> int | None:
    if not isinstance(value, str):
        return None
    m = _TIME_HHMM_RE.match(value.strip())
    if not m:
        return None
    return int(m.group(1)) * 60 + int(m.group(2))


def _expand_period_segments(start_min: int, end_min: int) -> list[tuple[int, int]]:
    """Expand `[start_min, end_min)` into 1 or 2 non-wrapping intervals within `[0, 1440)`."""
    if start_min < end_min:
        return [(start_min, end_min)]
    # Wraps across midnight (e.g. 22:00 -> 06:00)
    segments: list[tuple[int, int]] = []
    if start_min < 1440:
        segments.append((start_min, 1440))
    if end_min > 0:
        segments.append((0, end_min))
    return segments


def _check_periods(
    plans: list[Any],
    errors: list[dict[str, str]],
) -> None:
    """Validate `period` HH:MM formatting and non-overlapping intervals across all plans."""
    # Each entry: (start_m, end_m, plan_idx, raw_pair)
    all_segments: list[tuple[int, int, int, list[str]]] = []

    for plan_idx, plan in enumerate(plans):
        if not isinstance(plan, dict):
            continue
        raw_periods = plan.get("period")
        if raw_periods is None:
            continue
        if not isinstance(raw_periods, list):
            continue

        for p_idx, pair in enumerate(raw_periods):
            pointer = f"/plans/{plan_idx}/period/{p_idx}"
            if not isinstance(pair, list) or len(pair) != 2:
                continue
            start_m = _parse_hhmm_minutes(pair[0])
            end_m = _parse_hhmm_minutes(pair[1])
            if start_m is None or end_m is None:
                errors.append(
                    {
                        "pointer": pointer,
                        "message": f"Invalid HH:MM period pair: {pair!r}",
                    }
                )
                continue
            if start_m == end_m:
                errors.append(
                    {
                        "pointer": pointer,
                        "message": f"Zero-length period {pair[0]} - {pair[1]} is invalid",
                    }
                )
                continue

            new_segs = _expand_period_segments(start_m, end_m)
            for ns, ne in new_segs:
                for os_, oe, other_plan_idx, other_pair in all_segments:
                    if ns < oe and os_ < ne:
                        errors.append(
                            {
                                "pointer": pointer,
                                "message": (
                                    f"Period {pair[0]}-{pair[1]} (plan {plan_idx}) overlaps "
                                    f"with {other_pair[0]}-{other_pair[1]} (plan {other_plan_idx})"
                                ),
                            }
                        )
                        break
                all_segments.append((ns, ne, plan_idx, [str(pair[0]), str(pair[1])]))


def _check_plan_semantics(
    plan_idx: int,
    plan: dict[str, Any],
    *,
    battle_data: BattleDataIndex,
    errors: list[dict[str, str]],
    warnings: list[WarningDict],
) -> None:
    rooms = plan.get("rooms")
    if not isinstance(rooms, dict):
        return

    # 1. Facility name validation (schema does not set additionalProperties: false)
    for fac_name in rooms:
        if fac_name not in VALID_FACILITIES:
            errors.append(
                {
                    "pointer": f"/plans/{plan_idx}/rooms/{fac_name}",
                    "message": (
                        f"Unknown facility '{fac_name}'; allowed: "
                        f"{', '.join(sorted(VALID_FACILITIES))}"
                    ),
                }
            )

    # 2. Duplicate operator conflict within the same plan + battle_data name check
    assigned_operators: dict[str, str] = {}  # operator_name -> first room location
    unknown_reported: set[str] = set()

    def _warn_unknown_operator(name: str, pointer: str) -> None:
        if not battle_data.loaded:
            return
        if not battle_data.has_operator(name) and name not in unknown_reported:
            unknown_reported.add(name)
            warnings.append(
                make_warning(
                    WarningCode.UNKNOWN_OPERATOR,
                    f"Operator '{name}' at {pointer} not found in local battle_data.json",
                )
            )

    for fac_name, fac_rooms in rooms.items():
        if fac_name not in VALID_FACILITIES or not isinstance(fac_rooms, list):
            continue
        for room_idx, room_cfg in enumerate(fac_rooms):
            if not isinstance(room_cfg, dict):
                continue
            rptr = f"/plans/{plan_idx}/rooms/{fac_name}/{room_idx}"
            is_skipped = bool(room_cfg.get("skip", False))
            use_groups = bool(room_cfg.get("use_operator_groups", False))

            raw_ops = room_cfg.get("operators")
            if isinstance(raw_ops, list) and not use_groups:
                for op_idx, op_name in enumerate(raw_ops):
                    if not isinstance(op_name, str) or not op_name.strip():
                        continue
                    clean_name = op_name.strip()
                    op_ptr = f"{rptr}/operators/{op_idx}"
                    _warn_unknown_operator(clean_name, op_ptr)
                    if not is_skipped:
                        prev_loc = assigned_operators.get(clean_name)
                        if prev_loc is not None:
                            errors.append(
                                {
                                    "pointer": op_ptr,
                                    "message": (
                                        f"Operator '{clean_name}' is assigned multiple times "
                                        f"in plan {plan_idx} (also at {prev_loc})"
                                    ),
                                }
                            )
                        else:
                            assigned_operators[clean_name] = f"{fac_name}[{room_idx}]"

            # Backup candidates & training A/B candidate lists: only check operator name existence
            for cand_field in ("candidates", "operatorsA", "operatorsB"):
                raw_cands = room_cfg.get(cand_field)
                if isinstance(raw_cands, list):
                    for c_idx, cand_name in enumerate(raw_cands):
                        if isinstance(cand_name, str) and cand_name.strip():
                            _warn_unknown_operator(
                                cand_name.strip(), f"{rptr}/{cand_field}/{c_idx}"
                            )

    # Check Fiammetta.target against battle_data
    fiam = plan.get("Fiammetta")
    if isinstance(fiam, dict):
        target = fiam.get("target")
        if isinstance(target, str) and target.strip():
            _warn_unknown_operator(target.strip(), f"/plans/{plan_idx}/Fiammetta/target")

    # 3. Drone target rationality check
    drones = plan.get("drones")
    if isinstance(drones, dict) and drones.get("enable", True) is True:
        drone_room = drones.get("room")
        drone_index = drones.get("index")
        if drone_room is None:
            errors.append(
                {
                    "pointer": f"/plans/{plan_idx}/drones",
                    "message": "Enabled drones configuration must specify target 'room'",
                }
            )
        elif (
            isinstance(drone_room, str)
            and drone_room in VALID_DRONE_ROOMS
            and isinstance(drone_index, int)
            and not isinstance(drone_index, bool)
        ):
            configured_rooms = rooms.get(drone_room)
            if isinstance(configured_rooms, list):
                if len(configured_rooms) == 0:
                    warnings.append(
                        make_warning(
                            WarningCode.DRONE_TARGET_EMPTY,
                            (
                                f"Plan {plan_idx} targets drones at '{drone_room}' "
                                f"index {drone_index}, but rooms.{drone_room} is empty"
                            ),
                        )
                    )
                elif drone_index > len(configured_rooms):
                    errors.append(
                        {
                            "pointer": f"/plans/{plan_idx}/drones/index",
                            "message": (
                                f"Drone target index {drone_index} exceeds configured "
                                f"rooms.{drone_room} count ({len(configured_rooms)})"
                            ),
                        }
                    )


class InfraValidator:
    """Service implementing `InfraServiceProtocol` for `infra_validate`."""

    def __init__(
        self,
        *,
        refs: RefStore | None = None,
        paths: Paths | None = None,
        battle_data: BattleDataIndex | None = None,
        schema: dict[str, Any] | None = None,
    ) -> None:
        self._refs = refs
        self._paths = paths
        self._battle_data = battle_data
        self._schema = schema

    def _get_schema(self) -> dict[str, Any]:
        if self._schema is not None:
            return self._schema
        return load_infra_schema(self._paths)

    def _get_battle_data(self) -> BattleDataIndex:
        if self._battle_data is not None:
            return self._battle_data
        return load_battle_data(self._paths)

    def _load_input(
        self,
        *,
        json_data: dict[str, Any] | str | None,
        path: str | Path | None,
        infra_ref: str | None,
    ) -> tuple[Any | None, str | None]:
        provided = sum(x is not None for x in (json_data, path, infra_ref))
        if provided != 1:
            raise MaacpError(
                ErrorCode.SCHEMA_INVALID,
                "Exactly one of json, path, or infra_ref must be provided",
                details={"provided_count": provided},
            )

        if infra_ref is not None:
            if self._refs is None:
                raise MaacpError(
                    ErrorCode.REF_NOT_FOUND,
                    f"Reference store unavailable to resolve {infra_ref}",
                    details={"ref": infra_ref},
                )
            record, payload = self._refs.get(infra_ref)
            if record.kind != "infra":
                raise MaacpError(
                    ErrorCode.REF_NOT_FOUND,
                    f"Reference {infra_ref} is kind '{record.kind}', expected 'infra'",
                    details={"ref": infra_ref, "kind": record.kind},
                )
            return payload, None

        if path is not None:
            file_path = Path(path)
            if not file_path.is_file():
                raise MaacpError(
                    ErrorCode.SCHEMA_INVALID,
                    f"Infra schedule file not found: {file_path}",
                    details={"path": str(file_path)},
                )
            try:
                raw_text = file_path.read_text(encoding="utf-8")
            except (OSError, UnicodeDecodeError) as exc:
                return None, f"Failed to read file as UTF-8: {exc}"
            try:
                return json.loads(raw_text), None
            except json.JSONDecodeError as exc:
                return None, f"Invalid JSON: {exc}"

        assert json_data is not None
        if isinstance(json_data, str):
            try:
                return json.loads(json_data), None
            except json.JSONDecodeError as exc:
                return None, f"Invalid JSON: {exc}"
        return json_data, None

    def validate(
        self,
        *,
        json_data: dict[str, Any] | str | None = None,
        path: str | None = None,
        infra_ref: str | None = None,
        plan_index: int | None = None,
        register_ref: bool = True,
    ) -> dict[str, Any]:
        """Validate a custom infrastructure schedule JSON (MCP_SPEC.md §8)."""
        parsed, load_err = self._load_input(
            json_data=json_data, path=path, infra_ref=infra_ref
        )
        if load_err is not None:
            return {
                "ok": True,
                "valid": False,
                "errors": [{"pointer": "", "message": load_err}],
                "warnings": [],
                "plans": [],
            }

        schema = self._get_schema()
        validator = Draft7Validator(schema)
        errors: list[dict[str, str]] = []
        warnings: list[WarningDict] = []

        for err in sorted(validator.iter_errors(parsed), key=lambda e: list(e.absolute_path)):
            errors.append(
                {
                    "pointer": _json_pointer(err.absolute_path),
                    "message": err.message,
                }
            )

        plans_summary: list[dict[str, Any]] = []
        if isinstance(parsed, dict):
            raw_plans = parsed.get("plans")
            if isinstance(raw_plans, list):
                if len(raw_plans) == 0:
                    errors.append(
                        {
                            "pointer": "/plans",
                            "message": "plans must not be empty",
                        }
                    )
                else:
                    battle_data = self._get_battle_data()
                    _check_periods(raw_plans, errors)
                    for idx, plan in enumerate(raw_plans):
                        if not isinstance(plan, dict):
                            continue
                        _check_plan_semantics(
                            idx,
                            plan,
                            battle_data=battle_data,
                            errors=errors,
                            warnings=warnings,
                        )
                        rooms = plan.get("rooms")
                        facilities = list(rooms.keys()) if isinstance(rooms, dict) else []
                        summary_entry: dict[str, Any] = {
                            "index": idx,
                            "name": str(plan.get("name") or f"Plan {idx}"),
                            "facilities": facilities,
                        }
                        if "period" in plan and plan["period"] is not None:
                            summary_entry["period"] = plan["period"]
                        plans_summary.append(summary_entry)

                    if plan_index is not None and not (0 <= plan_index < len(raw_plans)):
                        errors.append(
                            {
                                "pointer": "/plans",
                                "message": (
                                    f"plan_index {plan_index} out of range "
                                    f"(0..{len(raw_plans) - 1})"
                                ),
                            }
                        )

        valid = len(errors) == 0
        stored_ref: str | None = None
        if valid and register_ref and self._refs is not None and isinstance(parsed, dict):
            record = self._refs.put(
                "infra",
                parsed,
                meta={
                    "title": parsed.get("title"),
                    "plan_count": len(plans_summary),
                },
            )
            stored_ref = record.ref

        result: dict[str, Any] = {
            "ok": True,
            "valid": valid,
            "errors": errors,
            "warnings": warnings,
            "plans": plans_summary,
        }
        if stored_ref is not None:
            result["infra_ref"] = stored_ref
        return result


def validate_infra(
    *,
    json_data: dict[str, Any] | str | None = None,
    path: str | None = None,
    infra_ref: str | None = None,
    plan_index: int | None = None,
    refs: RefStore | None = None,
    paths: Paths | None = None,
    battle_data: BattleDataIndex | None = None,
    register_ref: bool = True,
) -> dict[str, Any]:
    """Convenience functional entry point for `infra_validate`."""
    validator = InfraValidator(refs=refs, paths=paths, battle_data=battle_data)
    return validator.validate(
        json_data=json_data,
        path=path,
        infra_ref=infra_ref,
        plan_index=plan_index,
        register_ref=register_ref,
    )


__all__ = [
    "VALID_DRONE_ROOMS",
    "VALID_FACILITIES",
    "InfraValidator",
    "load_infra_schema",
    "validate_infra",
]
