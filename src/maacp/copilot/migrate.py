# SPDX-License-Identifier: AGPL-3.0-only
"""Copilot v2 -> v3 module index migration (MCP_SPEC.md §7.3).

In Copilot v2 (zoot-plus-frontend `converter.ts`), `requirements.module` is an
index into the operator's module list (`charEquip`). In v3, `requirements.module`
is a module-type enum (`-1` unspecified, `0` original, `1=X`, `2=Y`, `3=A`, `4=D`).
"""

from __future__ import annotations

import copy
from typing import Any

from maacp.copilot.module_table import ModuleTable
from maacp.copilot.whitelist import is_int
from maacp.errors import WarningCode, WarningDict, make_warning
from maacp.gamedata.battle_data import BattleDataIndex

# MCP_SPEC.md §7.3 rule 2: X→1, Y→2, A→3, D→4, others/out-of-bounds→-1
MODULE_LETTER_TO_V3: dict[str, int] = {
    "X": 1,
    "Y": 2,
    "A": 3,
    "D": 4,
}


def _iter_operator_dicts(doc: dict[str, Any]) -> list[dict[str, Any]]:
    """Collect references to operator dicts in `opers[]` and `groups[].opers[]`."""
    opers: list[dict[str, Any]] = []
    raw_opers = doc.get("opers")
    if isinstance(raw_opers, list):
        for item in raw_opers:
            if isinstance(item, dict):
                opers.append(item)
    raw_groups = doc.get("groups")
    if isinstance(raw_groups, list):
        for grp in raw_groups:
            if isinstance(grp, dict) and isinstance(grp.get("opers"), list):
                for item in grp["opers"]:
                    if isinstance(item, dict):
                        opers.append(item)
    return opers


def needs_module_table(doc: dict[str, Any]) -> bool:
    """Return True if a v2 copilot has any operator requiring module index migration."""
    if doc.get("version") != 2:
        return False
    for oper in _iter_operator_dicts(doc):
        req = oper.get("requirements")
        if not isinstance(req, dict) or "module" not in req:
            continue
        mod = req["module"]
        if is_int(mod) and mod != -1:
            return True
    return False


def migrate_v2_to_v3(
    doc: dict[str, Any],
    *,
    module_table: ModuleTable | None = None,
    battle_data: BattleDataIndex | None = None,
) -> tuple[dict[str, Any], int | None, list[WarningDict]]:
    """Migrate a v2 copilot dict to v3 in a deep copy without mutating `doc`.

    Returns `(migrated_doc, migrated_from, warnings)`.
    If `doc.get("version") != 2`, returns `(copy, None, [])`.
    """
    migrated = copy.deepcopy(doc)
    warnings: list[WarningDict] = []

    if migrated.get("version") != 2:
        return migrated, None, warnings

    for oper in _iter_operator_dicts(migrated):
        req = oper.get("requirements")
        if not isinstance(req, dict) or "module" not in req:
            continue

        raw_mod = req["module"]
        if not is_int(raw_mod):
            # Leave non-int for whitelist validation to report cleanly
            continue

        if raw_mod == -1:
            continue

        op_name = str(oper.get("name") or "").strip()

        # Rule 4: Offline / unavailable module table -> -1 + MODULE_UNVERIFIED
        if module_table is None:
            req["module"] = -1
            warnings.append(
                make_warning(
                    WarningCode.MODULE_UNVERIFIED,
                    (
                        f"Module table unavailable (offline); reset v2 module index "
                        f"{raw_mod} for operator '{op_name}' to -1"
                    ),
                )
            )
            continue

        # Rule 2: index == 0 -> 0 (original module)
        if raw_mod == 0:
            req["module"] = 0
            continue

        modules = module_table.lookup(op_name, battle_data=battle_data)
        if modules is None or raw_mod < 0 or raw_mod >= len(modules):
            req["module"] = -1
            warnings.append(
                make_warning(
                    WarningCode.MODULE_UNVERIFIED,
                    (
                        f"v2 module index {raw_mod} for operator '{op_name}' "
                        "not found or out of bounds; reset to -1"
                    ),
                )
            )
            continue

        letter = modules[raw_mod].strip().upper()
        mapped = MODULE_LETTER_TO_V3.get(letter)
        if mapped is None:
            req["module"] = -1
            warnings.append(
                make_warning(
                    WarningCode.MODULE_UNVERIFIED,
                    (
                        f"Unmapped module type '{letter}' at v2 index {raw_mod} "
                        f"for operator '{op_name}'; reset to -1"
                    ),
                )
            )
        else:
            req["module"] = mapped

    # Rule 3: bump version to 3
    migrated["version"] = 3
    return migrated, 2, warnings


__all__ = [
    "MODULE_LETTER_TO_V3",
    "migrate_v2_to_v3",
    "needs_module_table",
]
