# SPDX-License-Identifier: AGPL-3.0-only
"""Operator and stage name index loaded from local MaaResource files.

Gracefully degrades to an empty index when MaaResource is not yet installed.
"""

from __future__ import annotations

import json
from collections.abc import Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from maacp.paths import Paths


def iter_resource_dirs(paths: Paths | None = None) -> list[Path]:
    """Return candidate MaaResource `resource/` directories in precedence order.

    Precedence (highest first, mirroring ARCHITECTURE.md §7.4):
    1. `paths.explicit_resource_dir` (and its `resource/` child if present)
    2. `resource-overlay/<sha>/resource` (from `resource-overlay/current.json`)
    3. `core/versions/<tag>/resource` (from `core/current.json`)
    4. `paths.explicit_core_dir/resource` (and `paths.explicit_core_dir`)
    """
    if paths is None:
        return []

    dirs: list[Path] = []
    seen: set[Path] = set()

    def _add(candidate: Path | None) -> None:
        if candidate is None:
            return
        if candidate.is_dir():
            resolved = candidate.resolve()
            if resolved not in seen:
                seen.add(resolved)
                dirs.append(resolved)

    # 1. Explicit resource override
    if paths.explicit_resource_dir is not None:
        _add(paths.explicit_resource_dir / "resource")
        _add(paths.explicit_resource_dir)

    # 2. MaaResource overlay
    if paths.resource_overlay_current_json.is_file():
        try:
            overlay_meta = json.loads(
                paths.resource_overlay_current_json.read_text(encoding="utf-8")
            )
            sha = overlay_meta.get("sha") if isinstance(overlay_meta, dict) else None
            if isinstance(sha, str) and sha.strip():
                sha_dir = paths.resource_overlay_sha_dir(sha.strip())
                _add(sha_dir / "resource")
                _add(sha_dir)
        except (OSError, json.JSONDecodeError):
            pass

    # 3. Installed core version resource
    if paths.core_current_json.is_file():
        try:
            core_meta = json.loads(paths.core_current_json.read_text(encoding="utf-8"))
            tag = core_meta.get("tag") if isinstance(core_meta, dict) else None
            if isinstance(tag, str) and tag.strip():
                _add(paths.core_version_resource_dir(tag.strip()))
        except (OSError, json.JSONDecodeError):
            pass

    # 4. Explicit core dir fallback
    if paths.explicit_core_dir is not None:
        _add(paths.explicit_core_dir / "resource")
        _add(paths.explicit_core_dir)

    return dirs


def find_resource_file(
    relative_candidates: Sequence[str],
    *,
    paths: Paths | None = None,
    resource_dirs: Sequence[Path] | None = None,
) -> Path | None:
    """Locate the highest-precedence existing file matching any relative path."""
    dirs = list(resource_dirs) if resource_dirs is not None else iter_resource_dirs(paths)
    for base in dirs:
        for rel in relative_candidates:
            candidate = base / rel
            if candidate.is_file():
                return candidate
    return None


def _normalize_name(name: str) -> str:
    return name.strip().casefold()


@dataclass(slots=True)
class BattleDataIndex:
    """In-memory index of Arknights operator and stage names from MaaResource."""

    char_id_to_name: dict[str, str] = field(default_factory=dict)
    name_to_char_id: dict[str, str] = field(default_factory=dict)
    operator_names: set[str] = field(default_factory=set)
    _operator_names_norm: set[str] = field(default_factory=set)
    stage_id_to_info: dict[str, dict[str, Any]] = field(default_factory=dict)
    stage_code_to_id: dict[str, str] = field(default_factory=dict)
    loaded: bool = False
    sources: list[str] = field(default_factory=list)

    def add_operator(
        self,
        name: str,
        *,
        char_id: str | None = None,
        aliases: Sequence[str] = (),
    ) -> None:
        clean_name = name.strip()
        if not clean_name:
            return
        self.operator_names.add(clean_name)
        norm = _normalize_name(clean_name)
        self._operator_names_norm.add(norm)
        if char_id:
            clean_id = char_id.strip()
            if clean_id:
                self.char_id_to_name[clean_id] = clean_name
                self.name_to_char_id[norm] = clean_id
        for alias in aliases:
            clean_alias = alias.strip()
            if not clean_alias:
                continue
            self.operator_names.add(clean_alias)
            alias_norm = _normalize_name(clean_alias)
            self._operator_names_norm.add(alias_norm)
            if char_id and alias_norm not in self.name_to_char_id:
                self.name_to_char_id[alias_norm] = char_id.strip()

    def add_stage(
        self,
        stage_id: str,
        *,
        code: str | None = None,
        name: str | None = None,
        extra: dict[str, Any] | None = None,
    ) -> None:
        clean_id = stage_id.strip()
        if not clean_id:
            return
        info: dict[str, Any] = dict(extra) if extra else {}
        info["stage_id"] = clean_id
        if code:
            clean_code = code.strip()
            info["code"] = clean_code
            self.stage_code_to_id[_normalize_name(clean_code)] = clean_id
        if name:
            info["name"] = name.strip()
        self.stage_id_to_info[clean_id] = info

    def has_operator(self, name: str) -> bool:
        """Return True if `name` (or char_id) exists in the loaded operator index."""
        clean = name.strip()
        if not clean:
            return False
        return _normalize_name(clean) in self._operator_names_norm or clean in self.char_id_to_name

    def get_char_id(self, name: str) -> str | None:
        """Resolve an operator display name (or char_id) to its canonical `char_id`."""
        clean = name.strip()
        if not clean:
            return None
        if clean in self.char_id_to_name:
            return clean
        return self.name_to_char_id.get(_normalize_name(clean))

    def get_operator_name(self, char_id: str) -> str | None:
        """Resolve a `char_id` to its display name."""
        return self.char_id_to_name.get(char_id.strip())

    def get_stage(self, stage_id_or_code: str) -> dict[str, Any] | None:
        """Look up stage metadata by `stage_id` or stage `code`."""
        clean = stage_id_or_code.strip()
        if not clean:
            return None
        if clean in self.stage_id_to_info:
            return self.stage_id_to_info[clean]
        mapped = self.stage_code_to_id.get(_normalize_name(clean))
        if mapped is not None:
            return self.stage_id_to_info.get(mapped)
        return None


def _ingest_operators_collection(index: BattleDataIndex, raw: Any) -> None:
    if isinstance(raw, dict):
        for key, val in raw.items():
            key_str = str(key).strip()
            if isinstance(val, str):
                if key_str.startswith("char_"):
                    index.add_operator(val, char_id=key_str)
                else:
                    index.add_operator(key_str, char_id=val if val.startswith("char_") else None)
            elif isinstance(val, dict):
                raw_name = val.get("name") or val.get("appellation") or ""
                raw_id = val.get("id") or val.get("charId") or val.get("char_id")
                aliases: list[str] = []
                for alias_key in ("alias", "aliases", "appellation"):
                    a_val = val.get(alias_key)
                    if isinstance(a_val, str) and a_val != raw_name:
                        aliases.append(a_val)
                    elif isinstance(a_val, list):
                        aliases.extend(str(x) for x in a_val if isinstance(x, str))
                if raw_name:
                    char_id = (
                        str(raw_id)
                        if raw_id
                        else (key_str if key_str.startswith("char_") else None)
                    )
                    index.add_operator(str(raw_name), char_id=char_id, aliases=aliases)
                elif key_str:
                    index.add_operator(
                        key_str,
                        char_id=str(raw_id) if raw_id else None,
                        aliases=aliases,
                    )
    elif isinstance(raw, list):
        for item in raw:
            if isinstance(item, str):
                index.add_operator(item)
            elif isinstance(item, dict):
                raw_name = item.get("name")
                raw_id = item.get("id") or item.get("charId") or item.get("char_id")
                aliases_list: list[str] = []
                for alias_key in ("alias", "aliases", "appellation"):
                    a_val = item.get(alias_key)
                    if isinstance(a_val, str) and a_val != raw_name:
                        aliases_list.append(a_val)
                    elif isinstance(a_val, list):
                        aliases_list.extend(str(x) for x in a_val if isinstance(x, str))
                if isinstance(raw_name, str) and raw_name.strip():
                    index.add_operator(
                        raw_name,
                        char_id=str(raw_id) if raw_id else None,
                        aliases=aliases_list,
                    )


def _ingest_stages_collection(index: BattleDataIndex, raw: Any) -> None:
    if isinstance(raw, dict):
        for key, val in raw.items():
            if isinstance(val, dict):
                stage_id = str(val.get("stageId") or val.get("stage_id") or val.get("id") or key)
                code = val.get("code")
                name = val.get("name")
                index.add_stage(
                    stage_id,
                    code=str(code) if code is not None else None,
                    name=str(name) if name is not None else None,
                    extra=val,
                )
            elif isinstance(val, str):
                index.add_stage(str(key), code=val)
    elif isinstance(raw, list):
        for item in raw:
            if isinstance(item, dict):
                stage_id = item.get("stageId") or item.get("stage_id") or item.get("id")
                code = item.get("code")
                name = item.get("name")
                if stage_id or code:
                    index.add_stage(
                        str(stage_id or code),
                        code=str(code) if code is not None else None,
                        name=str(name) if name is not None else None,
                        extra=item,
                    )


def _ingest_battle_data_payload(index: BattleDataIndex, payload: Any) -> None:
    if isinstance(payload, list):
        _ingest_operators_collection(index, payload)
        return
    if not isinstance(payload, dict):
        return

    matched_section = False
    for oper_key in ("operators", "opers", "chars", "characters"):
        if oper_key in payload:
            _ingest_operators_collection(index, payload[oper_key])
            matched_section = True
    for stage_key in ("stages", "levels"):
        if stage_key in payload:
            _ingest_stages_collection(index, payload[stage_key])
            matched_section = True

    if not matched_section:
        # Flat mapping like {"char_002_amiya": {"name": "阿米娅"}} or {"阿米娅": {...}}
        _ingest_operators_collection(index, payload)


def load_battle_data(
    paths: Paths | None = None,
    *,
    resource_dirs: Sequence[Path] | None = None,
) -> BattleDataIndex:
    """Load operator & stage name index from local MaaResource files.

    Never raises on missing or malformed resource files; returns an empty
    `BattleDataIndex(loaded=False)` when no usable data is present.
    """
    index = BattleDataIndex()

    battle_file = find_resource_file(
        ("battle_data.json", "battle/battle_data.json", "opers.json", "oper_data.json"),
        paths=paths,
        resource_dirs=resource_dirs,
    )
    if battle_file is not None:
        try:
            payload = json.loads(battle_file.read_text(encoding="utf-8"))
            _ingest_battle_data_payload(index, payload)
            index.loaded = True
            index.sources.append(str(battle_file))
        except (OSError, json.JSONDecodeError):
            pass

    stages_file = find_resource_file(
        ("stages.json",),
        paths=paths,
        resource_dirs=resource_dirs,
    )
    if stages_file is not None:
        try:
            payload = json.loads(stages_file.read_text(encoding="utf-8"))
            if isinstance(payload, dict) and "stages" in payload:
                _ingest_stages_collection(index, payload["stages"])
            else:
                _ingest_stages_collection(index, payload)
            index.loaded = True
            index.sources.append(str(stages_file))
        except (OSError, json.JSONDecodeError):
            pass

    return index


__all__ = [
    "BattleDataIndex",
    "find_resource_file",
    "iter_resource_dirs",
    "load_battle_data",
]
