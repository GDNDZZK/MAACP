# SPDX-License-Identifier: AGPL-3.0-only
"""Copilot validator: pure-whitelist checks, v2->v3 migration, and RefStore registration.

Strictly aligned with MCP_SPEC.md §7.1–§7.3 and `CopilotServiceProtocol`.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from maacp.copilot.migrate import migrate_v2_to_v3, needs_module_table
from maacp.copilot.module_table import ModuleTable, ModuleTableStore
from maacp.copilot.sss import validate_sss_copilot
from maacp.copilot.whitelist import (
    MAX_JSON_BYTES,
    check_structure_limits,
    validate_standard_copilot_whitelist,
)
from maacp.errors import ErrorCode, MaacpError, WarningDict
from maacp.gamedata.battle_data import BattleDataIndex, load_battle_data
from maacp.paths import Paths
from maacp.store.refs import RefStore

VALID_COPILOT_KINDS: frozenset[str] = frozenset({"copilot", "sss", "paradox"})


@dataclass(slots=True)
class CopilotValidationResult:
    """Structured result of validating (and optionally migrating/cleaning) a copilot."""

    valid: bool
    kind: str
    cleaned: dict[str, Any] | None = None
    migrated_from: int | None = None
    warnings: list[WarningDict] = field(default_factory=list)
    reasons: list[str] = field(default_factory=list)
    stats: dict[str, int] = field(default_factory=lambda: {"opers": 0, "groups": 0, "actions": 0})
    stage_name: str | None = None
    minimum_required: str | None = None
    core_compatible: bool = True
    copilot_ref: str | None = None

    def to_dict(self, *, include_cleaned: bool = False) -> dict[str, Any]:
        """Serialize to the MCP_SPEC.md §7.1 `copilot_validate` response payload."""
        payload: dict[str, Any] = {
            "ok": True,
            "valid": self.valid,
            "kind": self.kind,
            "warnings": list(self.warnings),
            "reasons": list(self.reasons),
            "stats": dict(self.stats),
            "stage_name": self.stage_name,
            "minimum_required": self.minimum_required,
            "core_compatible": self.core_compatible,
        }
        if self.migrated_from is not None:
            payload["migrated_from"] = self.migrated_from
        if self.copilot_ref is not None:
            payload["copilot_ref"] = self.copilot_ref
        if include_cleaned and self.cleaned is not None:
            payload["cleaned"] = self.cleaned
        return payload


def _read_installed_core_version(paths: Paths | None) -> str | None:
    if paths is None or not paths.core_current_json.is_file():
        return None
    try:
        meta = json.loads(paths.core_current_json.read_text(encoding="utf-8"))
        tag = meta.get("tag") if isinstance(meta, dict) else None
        return str(tag).strip() if isinstance(tag, str) and tag.strip() else None
    except (OSError, json.JSONDecodeError):
        return None


def _extract_copilot_payload(stored: Any) -> Any:
    """Unwrap RefStore copilot blobs that may store `{"copilot": {...}, "attribution": ...}`."""
    if isinstance(stored, dict) and "copilot" in stored and isinstance(stored["copilot"], dict):
        return stored["copilot"]
    return stored


class CopilotValidator:
    """Service implementing `CopilotServiceProtocol` for `copilot_validate` & `TaskSpec`."""

    def __init__(
        self,
        *,
        refs: RefStore | None = None,
        paths: Paths | None = None,
        module_table_store: ModuleTableStore | None = None,
        module_table: ModuleTable | None = None,
        battle_data: BattleDataIndex | None = None,
        core_version: str | None = None,
        allow_network: bool = True,
    ) -> None:
        self._refs = refs
        self._paths = paths
        self._module_table_store = (
            module_table_store
            if module_table_store is not None
            else (ModuleTableStore(paths=paths) if paths is not None else None)
        )
        self._fixed_module_table = module_table
        self._battle_data = battle_data
        self._core_version = core_version
        self._allow_network = allow_network

    def _resolve_core_version(self) -> str | None:
        if self._core_version is not None:
            return self._core_version
        return _read_installed_core_version(self._paths)

    def _resolve_battle_data(self) -> BattleDataIndex:
        if self._battle_data is not None:
            return self._battle_data
        return load_battle_data(self._paths)

    def _load_input(
        self,
        *,
        copilot_ref: str | None,
        json_data: dict[str, Any] | str | None,
        path: str | Path | None,
    ) -> tuple[Any | None, str | None]:
        """Resolve three-choose-one input source.

        Returns `(parsed_json, parse_or_size_error_reason)`.
        Raises `MaacpError(SCHEMA_INVALID)` on invalid argument combinations or missing file,
        and `MaacpError(REF_NOT_FOUND)` on missing `copilot_ref`.
        """
        provided = sum(x is not None for x in (copilot_ref, json_data, path))
        if provided != 1:
            raise MaacpError(
                ErrorCode.SCHEMA_INVALID,
                "Exactly one of copilot_ref, json, or path must be provided",
                details={"provided_count": provided},
            )

        if copilot_ref is not None:
            if self._refs is None:
                raise MaacpError(
                    ErrorCode.REF_NOT_FOUND,
                    f"Reference store unavailable to resolve {copilot_ref}",
                    details={"ref": copilot_ref},
                )
            record, payload = self._refs.get(copilot_ref)
            if record.kind != "copilot":
                raise MaacpError(
                    ErrorCode.REF_NOT_FOUND,
                    f"Reference {copilot_ref} is kind '{record.kind}', expected 'copilot'",
                    details={"ref": copilot_ref, "kind": record.kind},
                )
            raw_obj = _extract_copilot_payload(payload)
            encoded_len = len(json.dumps(raw_obj, ensure_ascii=False).encode("utf-8"))
            if encoded_len > MAX_JSON_BYTES:
                return None, f"JSON size {encoded_len} bytes exceeds limit {MAX_JSON_BYTES} bytes"
            return raw_obj, None

        if path is not None:
            file_path = Path(path)
            if not file_path.is_file():
                raise MaacpError(
                    ErrorCode.SCHEMA_INVALID,
                    f"Copilot file not found: {file_path}",
                    details={"path": str(file_path)},
                )
            try:
                file_size = file_path.stat().st_size
            except OSError as exc:
                raise MaacpError(
                    ErrorCode.SCHEMA_INVALID,
                    f"Failed to stat copilot file {file_path}: {exc}",
                    details={"path": str(file_path)},
                ) from exc
            if file_size > MAX_JSON_BYTES:
                return None, f"File size {file_size} bytes exceeds limit {MAX_JSON_BYTES} bytes"
            try:
                raw_text = file_path.read_text(encoding="utf-8")
            except (OSError, UnicodeDecodeError) as exc:
                return None, f"Failed to read copilot file as UTF-8: {exc}"
            try:
                return json.loads(raw_text), None
            except json.JSONDecodeError as exc:
                return None, f"Invalid JSON: {exc}"

        assert json_data is not None
        if isinstance(json_data, str):
            byte_len = len(json_data.encode("utf-8"))
            if byte_len > MAX_JSON_BYTES:
                return None, f"JSON size {byte_len} bytes exceeds limit {MAX_JSON_BYTES} bytes"
            try:
                return json.loads(json_data), None
            except json.JSONDecodeError as exc:
                return None, f"Invalid JSON: {exc}"

        if isinstance(json_data, dict):
            try:
                encoded_len = len(json.dumps(json_data, ensure_ascii=False).encode("utf-8"))
            except (TypeError, ValueError) as exc:
                return None, f"Input object is not JSON-serializable: {exc}"
            if encoded_len > MAX_JSON_BYTES:
                return None, f"JSON size {encoded_len} bytes exceeds limit {MAX_JSON_BYTES} bytes"
            return json_data, None

        return None, "Copilot root must be a JSON object"

    async def validate_detailed(
        self,
        *,
        copilot_ref: str | None = None,
        json_data: dict[str, Any] | str | None = None,
        path: str | Path | None = None,
        kind: str = "copilot",
        register_ref: bool = True,
        core_version: str | None = None,
    ) -> CopilotValidationResult:
        """Validate, migrate (if v2), clean, and optionally persist a copilot."""
        if kind not in VALID_COPILOT_KINDS:
            raise MaacpError(
                ErrorCode.SCHEMA_INVALID,
                f"Invalid copilot kind: {kind!r}",
                details={"kind": kind, "allowed": sorted(VALID_COPILOT_KINDS)},
            )

        parsed, load_err = self._load_input(
            copilot_ref=copilot_ref, json_data=json_data, path=path
        )
        if load_err is not None:
            return CopilotValidationResult(valid=False, kind=kind, reasons=[load_err])

        if not isinstance(parsed, dict):
            return CopilotValidationResult(
                valid=False, kind=kind, reasons=["Copilot root must be a JSON object"]
            )

        # Rule 1: depth & string length checks
        struct_reasons = check_structure_limits(parsed)
        if struct_reasons:
            return CopilotValidationResult(
                valid=False,
                kind=kind,
                reasons=struct_reasons,
                stage_name=parsed.get("stage_name")
                if isinstance(parsed.get("stage_name"), str)
                else None,
                minimum_required=parsed.get("minimum_required")
                if isinstance(parsed.get("minimum_required"), str)
                else None,
            )

        effective_core_version = (
            core_version if core_version is not None else self._resolve_core_version()
        )

        if kind == "sss":
            cleaned, warnings, reasons, stats, core_compatible = validate_sss_copilot(
                parsed, installed_core_version=effective_core_version
            )
            migrated_from: int | None = None
        else:
            # v2 -> v3 migration before v3 whitelist range checks
            migrated_warnings: list[WarningDict] = []
            working_doc = parsed
            migrated_from = None
            if parsed.get("version") == 2:
                battle_data = self._resolve_battle_data()
                table: ModuleTable | None = self._fixed_module_table
                if (
                    table is None
                    and needs_module_table(parsed)
                    and self._module_table_store is not None
                ):
                    table = await self._module_table_store.get_or_fetch(
                        battle_data=battle_data,
                        allow_network=self._allow_network,
                    )
                working_doc, migrated_from, migrated_warnings = migrate_v2_to_v3(
                    parsed, module_table=table, battle_data=battle_data
                )

            cleaned, wl_warnings, reasons, stats, core_compatible = (
                validate_standard_copilot_whitelist(
                    working_doc, installed_core_version=effective_core_version
                )
            )
            warnings = [*migrated_warnings, *wl_warnings]

        valid = len(reasons) == 0 and cleaned is not None
        stage_name = (
            cleaned.get("stage_name")
            if cleaned is not None and isinstance(cleaned.get("stage_name"), str)
            else (
                parsed.get("stage_name") if isinstance(parsed.get("stage_name"), str) else None
            )
        )
        minimum_required = (
            cleaned.get("minimum_required")
            if cleaned is not None and isinstance(cleaned.get("minimum_required"), str)
            else (
                parsed.get("minimum_required")
                if isinstance(parsed.get("minimum_required"), str)
                else None
            )
        )

        registered_ref: str | None = None
        if valid and cleaned is not None and register_ref and self._refs is not None:
            record = self._refs.put(
                "copilot",
                cleaned,
                meta={
                    "kind": kind,
                    "stage_name": stage_name,
                    "minimum_required": minimum_required,
                    "migrated_from": migrated_from,
                },
            )
            registered_ref = record.ref

        return CopilotValidationResult(
            valid=valid,
            kind=kind,
            cleaned=cleaned if valid else None,
            migrated_from=migrated_from,
            warnings=warnings,
            reasons=reasons,
            stats=stats,
            stage_name=stage_name,
            minimum_required=minimum_required,
            core_compatible=core_compatible,
            copilot_ref=registered_ref,
        )

    async def validate(
        self,
        *,
        copilot_ref: str | None = None,
        json_data: dict[str, Any] | str | None = None,
        path: str | None = None,
        kind: str = "copilot",
        include_cleaned: bool = False,
        register_ref: bool = True,
    ) -> dict[str, Any]:
        """Validate a copilot and return the MCP_SPEC.md §7.1 dict response."""
        result = await self.validate_detailed(
            copilot_ref=copilot_ref,
            json_data=json_data,
            path=path,
            kind=kind,
            register_ref=register_ref,
        )
        return result.to_dict(include_cleaned=include_cleaned)

    async def validate_and_require(
        self,
        *,
        copilot_ref: str | None = None,
        json_data: dict[str, Any] | str | None = None,
        path: str | Path | None = None,
        kind: str = "copilot",
        register_ref: bool = False,
    ) -> CopilotValidationResult:
        """Validate a copilot and raise `VALIDATION_REJECTED` if invalid."""
        result = await self.validate_detailed(
            copilot_ref=copilot_ref,
            json_data=json_data,
            path=path,
            kind=kind,
            register_ref=register_ref,
        )
        if not result.valid or result.cleaned is None:
            raise MaacpError(
                ErrorCode.VALIDATION_REJECTED,
                f"Copilot validation rejected ({len(result.reasons)} issue(s))",
                details={"reasons": result.reasons, "kind": kind},
            )
        return result


async def validate_copilot(
    *,
    copilot_ref: str | None = None,
    json_data: dict[str, Any] | str | None = None,
    path: str | Path | None = None,
    kind: str = "copilot",
    refs: RefStore | None = None,
    paths: Paths | None = None,
    module_table: ModuleTable | None = None,
    battle_data: BattleDataIndex | None = None,
    core_version: str | None = None,
    allow_network: bool = True,
    include_cleaned: bool = False,
    register_ref: bool = True,
) -> dict[str, Any]:
    """Convenience functional entry point for `copilot_validate`."""
    validator = CopilotValidator(
        refs=refs,
        paths=paths,
        module_table=module_table,
        battle_data=battle_data,
        core_version=core_version,
        allow_network=allow_network,
    )
    result = await validator.validate_detailed(
        copilot_ref=copilot_ref,
        json_data=json_data,
        path=path,
        kind=kind,
        register_ref=register_ref,
    )
    return result.to_dict(include_cleaned=include_cleaned)


__all__ = [
    "VALID_COPILOT_KINDS",
    "CopilotValidationResult",
    "CopilotValidator",
    "validate_copilot",
]
