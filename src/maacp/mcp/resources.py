# SPDX-License-Identifier: AGPL-3.0-only
"""MCP Resources registration and shared `maa://` URI resolution / pagination helpers.

Strictly aligned with MCP_SPEC.md §0.3, §8 (`ref_read`), §9 (Resources), and §10 (Skills).
"""

from __future__ import annotations

import base64
import json
import re
from collections.abc import Callable
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, unquote, urlsplit

from fastmcp import FastMCP
from fastmcp.exceptions import ResourceError

from maacp._version import LICENSE_SPDX, PROJECT_URL, __version__
from maacp.box.store import BoxStore, extract_merged_box_operators
from maacp.copilot.whitelist import (
    CANONICAL_ACTION_TYPES,
    MAX_ACTIONS,
    MAX_DELAY_MS,
    MAX_MAP_COORD,
    MAX_STRING_LENGTH,
    REQUIRED_TOP_LEVEL_KEYS,
)
from maacp.daemon.services import Services
from maacp.depot.export import DepotExporter, _normalize_depot_items
from maacp.errors import ErrorCode, MaacpError
from maacp.gamedata import GameDataService
from maacp.gamedata.items import ItemIndex
from maacp.infra.validate import load_infra_schema
from maacp.mcp.descriptions import (
    RES_DESC_ABOUT,
    RES_DESC_BOX,
    RES_DESC_COPILOT,
    RES_DESC_DEPOT,
    RES_DESC_INFRA,
    RES_DESC_INSTANCE_SCREENSHOT,
    RES_DESC_ITEMS,
    RES_DESC_POLICY,
    RES_DESC_RUN,
    RES_DESC_RUN_EVENTS,
    RES_DESC_RUN_LOG,
    RES_DESC_RUN_SCREENSHOT,
    RES_DESC_SCHEMA_COPILOT,
    RES_DESC_SCHEMA_INFRA,
    RES_DESC_SCHEMA_SSS,
    RES_DESC_SCHEMA_TASK,
    RES_DESC_SET,
    RES_DESC_SKILL_DETAIL,
    RES_DESC_SKILLS_INDEX,
    RES_DESC_STAGES,
    RES_DESC_STAGES_TODAY,
)
from maacp.tasks.policy import (
    POLICY_DEVICE_CONTROL,
    POLICY_STONE_GACHA,
    POLICY_UNTRUSTED_AUTHOR_TEXT,
)

_SKILL_NAME_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,63}$")


# ---------------------------------------------------------------------------
# Resource error wrapper
# ---------------------------------------------------------------------------


def _to_resource_error(exc: BaseException) -> ResourceError:
    if isinstance(exc, ResourceError):
        return exc
    if isinstance(exc, MaacpError):
        return ResourceError(json.dumps(exc.to_envelope(), ensure_ascii=False))
    err = MaacpError(ErrorCode.INTERNAL, f"Resource read failed: {type(exc).__name__}: {exc}")
    return ResourceError(json.dumps(err.to_envelope(), ensure_ascii=False))


def _to_json_str(payload: Any) -> str:
    return json.dumps(payload, ensure_ascii=False, indent=2)


# ---------------------------------------------------------------------------
# Skills discovery (dev `skills/` and packaged wheel `maacp/_skills/`)
# ---------------------------------------------------------------------------


def locate_skills_dir() -> Path | None:
    """Locate the MAACP skills directory in either packaged wheel or development tree."""
    pkg_root = Path(__file__).resolve().parents[1]  # src/maacp
    repo_root = Path(__file__).resolve().parents[3]  # <repo>
    candidates = [
        pkg_root / "_skills",
        repo_root / "skills",
        Path.cwd() / "skills",
    ]
    for candidate in candidates:
        if candidate.is_dir() and any(
            (child / "SKILL.md").is_file()
            for child in candidate.iterdir()
            if child.is_dir()
        ):
            return candidate
    return None


def _parse_frontmatter_meta(markdown: str) -> dict[str, str]:
    """Parse lightweight YAML frontmatter `name` and `description` without external deps."""
    meta: dict[str, str] = {}
    if not markdown.startswith("---\n"):
        return meta
    end_idx = markdown.find("\n---\n", 4)
    if end_idx == -1:
        return meta
    raw_block = markdown[4:end_idx]
    for line in raw_block.splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("#") or ":" not in stripped:
            continue
        key, val = stripped.split(":", 1)
        k = key.strip()
        v = val.strip()
        if len(v) >= 2 and v[0] == v[-1] and v[0] in {'"', "'"}:
            v = v[1:-1]
        if k in {"name", "description"} and v:
            meta[k] = v
    return meta


def list_skills() -> list[dict[str, str]]:
    """Return sorted metadata entries for all built-in skills."""
    skills_dir = locate_skills_dir()
    if skills_dir is None:
        return []
    entries: list[dict[str, str]] = []
    for child in sorted(skills_dir.iterdir(), key=lambda p: p.name):
        if not child.is_dir():
            continue
        skill_md = child / "SKILL.md"
        if not skill_md.is_file():
            continue
        text = skill_md.read_text(encoding="utf-8")
        meta = _parse_frontmatter_meta(text)
        name = meta.get("name") or child.name
        entries.append(
            {
                "name": name,
                "description": meta.get("description", ""),
                "uri": f"maa://skills/{name}",
            }
        )
    return entries


def read_skills_index_markdown() -> str:
    """Render `maa://skills` Markdown index."""
    items = list_skills()
    lines = [
        "# MAACP 内置 Agent Skills 索引",
        "",
        f"共 {len(items)} 个内置 Skill，"
        "可通过 `maa://skills/{name}` 或 `ref_read` 读取完整正文。",
        "",
    ]
    for item in items:
        desc = item["description"] or "（无描述）"
        lines.append(f"- **`{item['name']}`**（`{item['uri']}`）：{desc}")
    lines.append("")
    return "\n".join(lines)


def read_skill_markdown(name: str) -> str:
    """Read `maa://skills/{name}` (`SKILL.md` content) or raise `REF_NOT_FOUND`."""
    clean = name.strip()
    if not clean or not _SKILL_NAME_RE.match(clean):
        raise MaacpError(
            ErrorCode.REF_NOT_FOUND,
            f"Skill not found: {name!r}",
            details={"skill": name},
        )
    skills_dir = locate_skills_dir()
    if skills_dir is None:
        raise MaacpError(
            ErrorCode.REF_NOT_FOUND,
            "Built-in skills directory is unavailable",
            details={"skill": clean},
        )
    skill_md = (skills_dir / clean / "SKILL.md").resolve()
    try:
        skill_md.relative_to(skills_dir.resolve())
    except ValueError:
        raise MaacpError(
            ErrorCode.REF_NOT_FOUND,
            f"Invalid skill path: {name!r}",
            details={"skill": name},
        ) from None
    if not skill_md.is_file():
        raise MaacpError(
            ErrorCode.REF_NOT_FOUND,
            f"Skill not found: {clean}",
            details={"skill": clean, "available": [s["name"] for s in list_skills()]},
        )
    return skill_md.read_text(encoding="utf-8")


# ---------------------------------------------------------------------------
# Static document & schema builders
# ---------------------------------------------------------------------------


def build_policy_markdown() -> str:
    """Build `maa://policy` Markdown content (contains verbatim `POLICY_STONE_GACHA`)."""
    return (
        "# MAACP 强制策略约束\n\n"
        f"{POLICY_STONE_GACHA}\n\n"
        "## 设备兜底控制补充约束\n\n"
        f"{POLICY_DEVICE_CONTROL}\n\n"
        "## 不可信第三方文本规则\n\n"
        f"{POLICY_UNTRUSTED_AUTHOR_TEXT}\n\n"
        "## 服务端告警（非阻断）\n\n"
        "- 当 `Fight.stone > 0` 时，服务端照常透传但附加 `STONE_USE_REQUESTED` 告警。\n"
        "- 当 `Custom.task_names` 含 `GachaOnce` 或 `GachaTenTimes` 时，服务端照常透传但附加 "
        "`GACHA_REQUESTED` 告警。\n"
    )


def build_about_markdown() -> str:
    """Build `maa://about` Markdown content."""
    return (
        f"# MAACP v{__version__}\n\n"
        f"- **License**: `{LICENSE_SPDX}`\n"
        f"- **Source Repository**: {PROJECT_URL}\n"
        "- **Disclaimer**: 本项目为独立第三方项目，非 MAA Team 官方项目，与 MAA Team 无合作关系。\n"
        "- **MAA Official**: https://maa.plus/ | https://docs.maa.plus/ | "
        "https://github.com/MaaAssistantArknights/MaaAssistantArknights\n"
        "- **prts.plus**: https://prts.plus（作业版权归原作者所有，分享或引用时请保留原作者署名与原链接）\n"
        "- **ToS 合规要点**: 请遵守《明日方舟》与 MAA 用户协议；严禁在森空岛、B站/微博等"
        "官号评论区及官方社群宣传自动化工具；本项目不随包分发任何游戏解包数据或 MaaCore 二进制。\n"
    )


def build_copilot_schema() -> dict[str, Any]:
    """Build JSON Schema 2020-12 for `maa://schema/copilot` aligned with MCP_SPEC.md §7.2."""
    return {
        "$schema": "https://json-schema.org/draft/2020-12/schema",
        "$id": "maa://schema/copilot",
        "title": "MAACP Copilot Whitelist Schema",
        "description": "MAA 自动抄作业 / 悖论模拟 JSON 纯白名单协议（MCP_SPEC.md §7.2）。",
        "type": "object",
        "required": list(REQUIRED_TOP_LEVEL_KEYS),
        "additionalProperties": False,
        "properties": {
            "version": {"type": "integer", "enum": [2, 3], "default": 3},
            "stage_name": {"type": "string", "minLength": 1, "maxLength": MAX_STRING_LENGTH},
            "difficulty": {"type": "integer", "minimum": 0, "maximum": 3},
            "minimum_required": {"type": "string", "minLength": 1},
            "doc": {
                "type": "object",
                "additionalProperties": False,
                "properties": {
                    "title": {"type": "string", "maxLength": MAX_STRING_LENGTH},
                    "details": {"type": "string", "maxLength": MAX_STRING_LENGTH},
                    "title_color": {"type": "string"},
                    "details_color": {"type": "string"},
                },
            },
            "opers": {
                "type": "array",
                "items": {
                    "type": "object",
                    "required": ["name"],
                    "additionalProperties": False,
                    "properties": {
                        "name": {"type": "string", "minLength": 1},
                        "role": {"type": "string"},
                        "skill": {"type": "integer", "minimum": 0, "maximum": 3},
                        "skill_usage": {"type": "integer", "minimum": 0, "maximum": 3},
                        "skill_times": {"type": "integer", "minimum": 0},
                        "requirements": {
                            "type": "object",
                            "additionalProperties": False,
                            "properties": {
                                "elite": {"type": "integer", "minimum": -1, "maximum": 2},
                                "level": {"type": "integer", "minimum": -1, "maximum": 90},
                                "skill_level": {"type": "integer", "minimum": -1, "maximum": 10},
                                "module": {"type": "integer", "minimum": -1, "maximum": 5},
                                "module_level": {"type": "integer", "minimum": -1, "maximum": 3},
                                "potential": {"type": "integer", "minimum": -1, "maximum": 6},
                            },
                        },
                    },
                },
            },
            "groups": {
                "type": "array",
                "items": {
                    "type": "object",
                    "required": ["name", "opers"],
                    "additionalProperties": False,
                    "properties": {
                        "name": {"type": "string", "minLength": 1},
                        "opers": {"type": "array", "items": {"type": "object"}},
                    },
                },
            },
            "actions": {
                "type": "array",
                "maxItems": MAX_ACTIONS,
                "items": {
                    "type": "object",
                    "properties": {
                        "type": {
                            "type": "string",
                            "enum": list(CANONICAL_ACTION_TYPES),
                            "default": "Deploy",
                        },
                        "name": {"type": "string"},
                        "location": {
                            "type": "array",
                            "minItems": 2,
                            "maxItems": 2,
                            "items": {
                                "type": "integer",
                                "minimum": 0,
                                "maximum": MAX_MAP_COORD,
                            },
                        },
                        "direction": {
                            "type": "string",
                            "enum": [
                                "Left",
                                "Right",
                                "Up",
                                "Down",
                                "None",
                                "左",
                                "右",
                                "上",
                                "下",
                                "无",
                            ],
                        },
                        "pre_delay": {
                            "type": "integer",
                            "minimum": 0,
                            "maximum": MAX_DELAY_MS,
                        },
                        "post_delay": {
                            "type": "integer",
                            "minimum": 0,
                            "maximum": MAX_DELAY_MS,
                        },
                    },
                },
            },
        },
    }


def build_sss_schema() -> dict[str, Any]:
    """Build JSON Schema 2020-12 for `maa://schema/sss` aligned with MCP_SPEC.md §7.2 rule 10."""
    return {
        "$schema": "https://json-schema.org/draft/2020-12/schema",
        "$id": "maa://schema/sss",
        "title": "MAACP SSS Copilot Whitelist Schema",
        "description": "MAA 保全派驻作业 JSON 纯白名单协议（MCP_SPEC.md §7.2 第 10 条）。",
        "type": "object",
        "required": ["type", "stage_name", "stages", "minimum_required"],
        "additionalProperties": False,
        "properties": {
            "type": {"type": "string", "const": "SSS"},
            "stage_name": {"type": "string", "minLength": 1},
            "minimum_required": {"type": "string", "minLength": 1},
            "doc": {"type": "object"},
            "opers": {"type": "array", "items": {"type": "object"}},
            "tool_men": {"type": "object"},
            "equipment": {"type": "array", "items": {"type": "string"}},
            "strategy": {"type": "string"},
            "buff": {"type": "string"},
            "drops": {"type": "array", "items": {"type": "string"}},
            "blacklist": {"type": "array", "items": {"type": "string"}},
            "stages": {
                "type": "array",
                "minItems": 1,
                "items": {
                    "type": "object",
                    "required": ["stage_name", "actions"],
                    "properties": {
                        "stage_name": {"type": "string"},
                        "strategies": {"type": "array"},
                        "draw_as_possible": {"type": "boolean"},
                        "actions": {"type": "array", "maxItems": MAX_ACTIONS},
                    },
                },
            },
        },
    }


# ---------------------------------------------------------------------------
# Ref & service payload helpers shared by Resources and `ref_read`
# ---------------------------------------------------------------------------


def _resolve_instance_uuid_fn(services: Services) -> Callable[[str], str | None]:
    def _resolver(instance_id: str) -> str | None:
        if services.instance_manager is None:
            return None
        try:
            return services.instance_manager.get(instance_id).uuid
        except MaacpError:
            return None

    return _resolver


def _load_box_payload(services: Services, ref: str) -> dict[str, Any]:
    if services.box is not None:
        concrete_ref = services.box.resolve_ref(ref)
        _, payload = services.refs.get(concrete_ref)
    else:
        store = BoxStore(services.refs, instance_uuid_resolver=_resolve_instance_uuid_fn(services))
        _, payload = store.load(ref)
    if not isinstance(payload, dict):
        raise MaacpError(
            ErrorCode.INTERNAL,
            f"Corrupted Box payload for {ref}",
            details={"ref": ref},
        )
    return payload


def _load_depot_payload(services: Services, ref: str) -> dict[str, Any]:
    if isinstance(services.depot, DepotExporter):
        _, payload = services.depot.resolve_ref(ref)
    else:
        exporter = DepotExporter(
            services.refs,
            paths=services.paths,
            instance_uuid_resolver=_resolve_instance_uuid_fn(services),
        )
        _, payload = exporter.resolve_ref(ref)
    if not isinstance(payload, dict):
        raise MaacpError(
            ErrorCode.INTERNAL,
            f"Corrupted Depot payload for {ref}",
            details={"ref": ref},
        )
    return payload


def _load_copilot_payload(services: Services, ref: str) -> dict[str, Any]:
    record, payload = services.refs.get(ref)
    if record.kind != "copilot":
        raise MaacpError(
            ErrorCode.REF_NOT_FOUND,
            f"Reference {ref} is kind '{record.kind}', expected 'copilot'",
            details={"ref": ref, "kind": record.kind},
        )
    if not isinstance(payload, dict):
        return {"copilot": payload, "attribution": record.meta.get("attribution")}
    out = dict(payload)
    if "attribution" not in out and isinstance(record.meta.get("attribution"), dict):
        out["attribution"] = dict(record.meta["attribution"])
    return out


def _load_typed_ref(services: Services, ref: str, expected_kind: str) -> Any:
    record, payload = services.refs.get(ref)
    if record.kind != expected_kind:
        raise MaacpError(
            ErrorCode.REF_NOT_FOUND,
            f"Reference {ref} is kind '{record.kind}', expected '{expected_kind}'",
            details={"ref": ref, "kind": record.kind},
        )
    return payload


def _load_stages(
    services: Services,
    *,
    client_type: str = "Official",
    open_today: bool = False,
) -> dict[str, Any]:
    if services.gamedata is None:
        raise MaacpError(ErrorCode.INTERNAL, "GameDataService is not configured")
    return services.gamedata.stage_catalog(
        client_type=client_type,
        open_today=open_today,
        include_activity=True,
        limit=10_000,
    )


def _load_items(services: Services) -> dict[str, Any]:
    index = (
        services.gamedata.load_item_index()
        if isinstance(services.gamedata, GameDataService)
        else ItemIndex.load(services.paths)
    )
    return {"ok": True, "items": index.all_items()}


def _parse_bool_query(raw: str | None, *, default: bool = False) -> bool:
    if raw is None:
        return default
    lowered = raw.strip().lower()
    if lowered in {"1", "true", "yes", "on"}:
        return True
    if lowered in {"0", "false", "no", "off", ""}:
        return False
    return default


def _parse_int_query(raw: str | None, *, default: int = 0) -> int:
    if raw is None or not raw.strip():
        return default
    try:
        return int(raw.strip())
    except ValueError as exc:
        raise MaacpError(
            ErrorCode.SCHEMA_INVALID,
            f"Invalid integer query parameter value: {raw!r}",
            details={"value": raw},
        ) from exc


# ---------------------------------------------------------------------------
# Unified URI resolver & paginator for `ref_read` (MCP_SPEC.md §8)
# ---------------------------------------------------------------------------


async def resolve_maa_uri(services: Services, uri: str) -> tuple[str, Any, list[Any] | None]:
    """Resolve a `maa://` URI into `(mime_type, payload, primary_list_or_none)`."""
    clean_uri = uri.strip()
    if not clean_uri:
        raise MaacpError(ErrorCode.SCHEMA_INVALID, "uri must not be empty")

    parsed = urlsplit(clean_uri)
    if parsed.scheme != "maa":
        raise MaacpError(
            ErrorCode.SCHEMA_INVALID,
            f"Unsupported URI scheme {parsed.scheme!r}; expected 'maa://...'",
            details={"uri": uri},
        )

    host = parsed.netloc
    raw_segments = [unquote(seg) for seg in parsed.path.split("/") if seg]
    qs = parse_qs(parsed.query, keep_blank_values=False)

    def _q1(key: str) -> str | None:
        vals = qs.get(key)
        return vals[-1] if vals else None

    if host == "policy" and not raw_segments:
        return "text/markdown", build_policy_markdown(), None

    if host == "about" and not raw_segments:
        return "text/markdown", build_about_markdown(), None

    if host == "skills":
        if not raw_segments:
            return "text/markdown", read_skills_index_markdown(), None
        if len(raw_segments) == 1:
            return "text/markdown", read_skill_markdown(raw_segments[0]), None
        raise MaacpError(
            ErrorCode.REF_NOT_FOUND, f"Unknown skills URI: {uri}", details={"uri": uri}
        )

    if host == "schema":
        if len(raw_segments) == 2 and raw_segments[0] == "task":
            if services.task_registry is None:
                raise MaacpError(ErrorCode.INTERNAL, "TaskRegistry is not configured")
            spec = services.task_registry.get(raw_segments[1])
            return "application/schema+json", spec.schema(), None
        if len(raw_segments) == 1:
            kind = raw_segments[0]
            if kind == "copilot":
                return "application/schema+json", build_copilot_schema(), None
            if kind == "sss":
                return "application/schema+json", build_sss_schema(), None
            if kind == "infra":
                return "application/schema+json", load_infra_schema(services.paths), None
        raise MaacpError(
            ErrorCode.REF_NOT_FOUND, f"Unknown schema URI: {uri}", details={"uri": uri}
        )

    if host == "stages":
        client_type = _q1("client_type") or "Official"
        if not raw_segments:
            data = _load_stages(services, client_type=client_type, open_today=False)
            return "application/json", data, list(data.get("items", []))
        if raw_segments == ["today"]:
            data = _load_stages(services, client_type=client_type, open_today=True)
            return "application/json", data, list(data.get("items", []))
        raise MaacpError(
            ErrorCode.REF_NOT_FOUND, f"Unknown stages URI: {uri}", details={"uri": uri}
        )

    if host == "items" and not raw_segments:
        data = _load_items(services)
        return "application/json", data, list(data.get("items", []))

    if host == "box" and len(raw_segments) == 1:
        payload = _load_box_payload(services, raw_segments[0])
        merged = extract_merged_box_operators(payload)
        return "application/json", payload, merged

    if host == "depot" and len(raw_segments) == 1:
        payload = _load_depot_payload(services, raw_segments[0])
        item_index = ItemIndex.load(services.paths)
        _, _, items = _normalize_depot_items(payload, item_index=item_index)
        return "application/json", payload, items

    if host == "copilot" and len(raw_segments) == 1:
        payload = _load_copilot_payload(services, raw_segments[0])
        actions = payload.get("actions")
        primary_list = list(actions) if isinstance(actions, list) else None
        return "application/json", payload, primary_list

    if host == "set" and len(raw_segments) == 1:
        payload = _load_typed_ref(services, raw_segments[0], "set")
        members = payload.get("members") if isinstance(payload, dict) else None
        primary_list = list(members) if isinstance(members, list) else None
        return "application/json", payload, primary_list

    if host == "infra" and len(raw_segments) == 1:
        payload = _load_typed_ref(services, raw_segments[0], "infra")
        plans = payload.get("plans") if isinstance(payload, dict) else None
        primary_list = list(plans) if isinstance(plans, list) else None
        return "application/json", payload, primary_list

    if host == "run" and raw_segments:
        if services.run_manager is None:
            raise MaacpError(ErrorCode.INTERNAL, "RunManager is not configured")
        run_id = raw_segments[0]
        if len(raw_segments) == 1:
            return "application/json", services.run_manager.get_run(run_id), None
        sub = raw_segments[1]
        if sub == "events" and len(raw_segments) == 2:
            since = _parse_int_query(_q1("since"), default=0)
            raw = _parse_bool_query(_q1("raw"), default=False)
            ndjson = services.run_manager.read_events(run_id, since=since, raw=raw)
            return "application/x-ndjson", ndjson, None
        if sub == "log" and len(raw_segments) == 2:
            return "text/plain", services.run_manager.read_log(run_id), None
        if sub == "screenshot":
            idx = 0
            if len(raw_segments) == 3:
                idx = _parse_int_query(raw_segments[2], default=0)
            elif len(raw_segments) != 2:
                raise MaacpError(
                    ErrorCode.REF_NOT_FOUND, f"Unknown run URI: {uri}", details={"uri": uri}
                )
            png_bytes = services.run_manager.read_screenshot(run_id, idx)
            return "image/png", png_bytes, None
        raise MaacpError(ErrorCode.REF_NOT_FOUND, f"Unknown run URI: {uri}", details={"uri": uri})

    if host == "instance" and len(raw_segments) == 2 and raw_segments[1] == "screenshot":
        if services.instance_manager is None:
            raise MaacpError(ErrorCode.INTERNAL, "InstanceManager is not configured")
        img_bytes, mime = await services.instance_manager.get_latest_screenshot(raw_segments[0])
        return mime, img_bytes, None

    raise MaacpError(
        ErrorCode.REF_NOT_FOUND,
        f"Unknown or unsupported resource URI: {uri}",
        details={"uri": uri},
    )


async def read_uri_paginated(
    services: Services,
    uri: str,
    *,
    offset: int = 0,
    limit: int = 50,
) -> dict[str, Any]:
    """Read and paginate any `maa://` URI for `ref_read` (MCP_SPEC.md §8)."""
    if offset < 0:
        raise MaacpError(
            ErrorCode.SCHEMA_INVALID,
            f"offset must be >= 0, got {offset}",
            details={"offset": offset},
        )
    if limit < 1:
        raise MaacpError(
            ErrorCode.SCHEMA_INVALID,
            f"limit must be >= 1, got {limit}",
            details={"limit": limit},
        )

    mime, payload, primary_list = await resolve_maa_uri(services, uri)

    # Optional ?field=<name> selector on dict payloads
    parsed = urlsplit(uri.strip())
    qs = parse_qs(parsed.query, keep_blank_values=False)
    field_vals = qs.get("field")
    if field_vals and isinstance(payload, dict):
        field_name = field_vals[-1]
        if field_name not in payload:
            raise MaacpError(
                ErrorCode.REF_NOT_FOUND,
                f"Field {field_name!r} not found in {uri}",
                details={"uri": uri, "field": field_name},
            )
        selected = payload[field_name]
        if isinstance(selected, list):
            primary_list = selected
        else:
            payload = selected
            primary_list = None

    if primary_list is not None:
        total = len(primary_list)
        sliced = primary_list[offset : offset + limit]
        res: dict[str, Any] = {
            "ok": True,
            "uri": uri,
            "mime": mime,
            "total": total,
            "offset": offset,
            "items": sliced,
        }
        if offset + len(sliced) < total:
            res["next_offset"] = offset + len(sliced)
        return res

    if isinstance(payload, list):
        total = len(payload)
        sliced = payload[offset : offset + limit]
        res = {
            "ok": True,
            "uri": uri,
            "mime": mime,
            "total": total,
            "offset": offset,
            "items": sliced,
        }
        if offset + len(sliced) < total:
            res["next_offset"] = offset + len(sliced)
        return res

    if isinstance(payload, bytes):
        b64 = base64.b64encode(payload).decode("ascii")
        res = {
            "ok": True,
            "uri": uri,
            "mime": mime,
            "total": 1,
            "offset": offset,
            "text": b64 if offset == 0 else "",
        }
        return res

    text = payload if isinstance(payload, str) else _to_json_str(payload)
    lines = text.splitlines()
    total = len(lines)
    sliced_lines = lines[offset : offset + limit]
    res = {
        "ok": True,
        "uri": uri,
        "mime": mime,
        "total": total,
        "offset": offset,
        "text": "\n".join(sliced_lines),
    }
    if offset + len(sliced_lines) < total:
        res["next_offset"] = offset + len(sliced_lines)
    return res


# ---------------------------------------------------------------------------
# FastMCP Resource registration (MCP_SPEC.md §9)
# ---------------------------------------------------------------------------


def register_resources(mcp: FastMCP, services: Services) -> None:
    """Register all MCP Resources & URI templates from MCP_SPEC.md §9 on `mcp`."""

    @mcp.resource(
        "maa://policy",
        name="policy",
        description=RES_DESC_POLICY,
        mime_type="text/markdown",
    )
    def policy_resource() -> str:
        return build_policy_markdown()

    @mcp.resource(
        "maa://about",
        name="about",
        description=RES_DESC_ABOUT,
        mime_type="text/markdown",
    )
    def about_resource() -> str:
        return build_about_markdown()

    @mcp.resource(
        "maa://schema/task/{type}",
        name="task_schema",
        description=RES_DESC_SCHEMA_TASK,
        mime_type="application/schema+json",
    )
    def task_schema_resource(type: str) -> str:
        try:
            if services.task_registry is None:
                raise MaacpError(ErrorCode.INTERNAL, "TaskRegistry is not configured")
            return _to_json_str(services.task_registry.get(type).schema())
        except Exception as exc:
            raise _to_resource_error(exc) from None

    @mcp.resource(
        "maa://schema/copilot",
        name="copilot_schema",
        description=RES_DESC_SCHEMA_COPILOT,
        mime_type="application/schema+json",
    )
    def copilot_schema_resource() -> str:
        return _to_json_str(build_copilot_schema())

    @mcp.resource(
        "maa://schema/sss",
        name="sss_schema",
        description=RES_DESC_SCHEMA_SSS,
        mime_type="application/schema+json",
    )
    def sss_schema_resource() -> str:
        return _to_json_str(build_sss_schema())

    @mcp.resource(
        "maa://schema/infra",
        name="infra_schema",
        description=RES_DESC_SCHEMA_INFRA,
        mime_type="application/schema+json",
    )
    def infra_schema_resource() -> str:
        try:
            return _to_json_str(load_infra_schema(services.paths))
        except Exception as exc:
            raise _to_resource_error(exc) from None

    @mcp.resource(
        "maa://stages",
        name="stages",
        description=RES_DESC_STAGES,
        mime_type="application/json",
    )
    def stages_resource() -> str:
        try:
            return _to_json_str(_load_stages(services, client_type="Official", open_today=False))
        except Exception as exc:
            raise _to_resource_error(exc) from None

    @mcp.resource(
        "maa://stages{?client_type}",
        name="stages_by_client",
        description=RES_DESC_STAGES,
        mime_type="application/json",
    )
    def stages_by_client_resource(client_type: str = "Official") -> str:
        try:
            return _to_json_str(_load_stages(services, client_type=client_type, open_today=False))
        except Exception as exc:
            raise _to_resource_error(exc) from None

    @mcp.resource(
        "maa://stages/today",
        name="stages_today",
        description=RES_DESC_STAGES_TODAY,
        mime_type="application/json",
    )
    def stages_today_resource() -> str:
        try:
            return _to_json_str(_load_stages(services, client_type="Official", open_today=True))
        except Exception as exc:
            raise _to_resource_error(exc) from None

    @mcp.resource(
        "maa://stages/today{?client_type}",
        name="stages_today_by_client",
        description=RES_DESC_STAGES_TODAY,
        mime_type="application/json",
    )
    def stages_today_by_client_resource(client_type: str = "Official") -> str:
        try:
            return _to_json_str(_load_stages(services, client_type=client_type, open_today=True))
        except Exception as exc:
            raise _to_resource_error(exc) from None

    @mcp.resource(
        "maa://items",
        name="items",
        description=RES_DESC_ITEMS,
        mime_type="application/json",
    )
    def items_resource() -> str:
        try:
            return _to_json_str(_load_items(services))
        except Exception as exc:
            raise _to_resource_error(exc) from None

    @mcp.resource(
        "maa://box/{ref}",
        name="box_snapshot",
        description=RES_DESC_BOX,
        mime_type="application/json",
    )
    def box_resource(ref: str) -> str:
        try:
            return _to_json_str(_load_box_payload(services, ref))
        except Exception as exc:
            raise _to_resource_error(exc) from None

    @mcp.resource(
        "maa://depot/{ref}",
        name="depot_snapshot",
        description=RES_DESC_DEPOT,
        mime_type="application/json",
    )
    def depot_resource(ref: str) -> str:
        try:
            return _to_json_str(_load_depot_payload(services, ref))
        except Exception as exc:
            raise _to_resource_error(exc) from None

    @mcp.resource(
        "maa://copilot/{ref}",
        name="copilot_payload",
        description=RES_DESC_COPILOT,
        mime_type="application/json",
    )
    def copilot_resource(ref: str) -> str:
        try:
            return _to_json_str(_load_copilot_payload(services, ref))
        except Exception as exc:
            raise _to_resource_error(exc) from None

    @mcp.resource(
        "maa://set/{ref}",
        name="set_payload",
        description=RES_DESC_SET,
        mime_type="application/json",
    )
    def set_resource(ref: str) -> str:
        try:
            return _to_json_str(_load_typed_ref(services, ref, "set"))
        except Exception as exc:
            raise _to_resource_error(exc) from None

    @mcp.resource(
        "maa://infra/{ref}",
        name="infra_payload",
        description=RES_DESC_INFRA,
        mime_type="application/json",
    )
    def infra_resource(ref: str) -> str:
        try:
            return _to_json_str(_load_typed_ref(services, ref, "infra"))
        except Exception as exc:
            raise _to_resource_error(exc) from None

    @mcp.resource(
        "maa://run/{run_id}",
        name="run_summary",
        description=RES_DESC_RUN,
        mime_type="application/json",
    )
    def run_resource(run_id: str) -> str:
        try:
            if services.run_manager is None:
                raise MaacpError(ErrorCode.INTERNAL, "RunManager is not configured")
            return _to_json_str(services.run_manager.get_run(run_id))
        except Exception as exc:
            raise _to_resource_error(exc) from None

    @mcp.resource(
        "maa://run/{run_id}/events{?since,raw}",
        name="run_events",
        description=RES_DESC_RUN_EVENTS,
        mime_type="application/x-ndjson",
    )
    def run_events_resource(run_id: str, since: int = 0, raw: bool = False) -> str:
        try:
            if services.run_manager is None:
                raise MaacpError(ErrorCode.INTERNAL, "RunManager is not configured")
            return services.run_manager.read_events(run_id, since=since, raw=raw)
        except Exception as exc:
            raise _to_resource_error(exc) from None

    @mcp.resource(
        "maa://run/{run_id}/log",
        name="run_log",
        description=RES_DESC_RUN_LOG,
        mime_type="text/plain",
    )
    def run_log_resource(run_id: str) -> str:
        try:
            if services.run_manager is None:
                raise MaacpError(ErrorCode.INTERNAL, "RunManager is not configured")
            return services.run_manager.read_log(run_id)
        except Exception as exc:
            raise _to_resource_error(exc) from None

    @mcp.resource(
        "maa://run/{run_id}/screenshot",
        name="run_screenshot_first",
        description=RES_DESC_RUN_SCREENSHOT,
        mime_type="image/png",
    )
    def run_screenshot_first_resource(run_id: str) -> bytes:
        try:
            if services.run_manager is None:
                raise MaacpError(ErrorCode.INTERNAL, "RunManager is not configured")
            return services.run_manager.read_screenshot(run_id, 0)
        except Exception as exc:
            raise _to_resource_error(exc) from None

    @mcp.resource(
        "maa://run/{run_id}/screenshot/{n}",
        name="run_screenshot",
        description=RES_DESC_RUN_SCREENSHOT,
        mime_type="image/png",
    )
    def run_screenshot_resource(run_id: str, n: int) -> bytes:
        try:
            if services.run_manager is None:
                raise MaacpError(ErrorCode.INTERNAL, "RunManager is not configured")
            return services.run_manager.read_screenshot(run_id, n)
        except Exception as exc:
            raise _to_resource_error(exc) from None

    @mcp.resource(
        "maa://instance/{id}/screenshot",
        name="instance_screenshot",
        description=RES_DESC_INSTANCE_SCREENSHOT,
        mime_type="image/jpeg",
    )
    async def instance_screenshot_resource(id: str) -> bytes:
        try:
            if services.instance_manager is None:
                raise MaacpError(ErrorCode.INTERNAL, "InstanceManager is not configured")
            img_bytes, _mime = await services.instance_manager.get_latest_screenshot(id)
            return img_bytes
        except Exception as exc:
            raise _to_resource_error(exc) from None

    @mcp.resource(
        "maa://skills",
        name="skills_index",
        description=RES_DESC_SKILLS_INDEX,
        mime_type="text/markdown",
    )
    def skills_index_resource() -> str:
        return read_skills_index_markdown()

    @mcp.resource(
        "maa://skills/{name}",
        name="skill_detail",
        description=RES_DESC_SKILL_DETAIL,
        mime_type="text/markdown",
    )
    def skill_detail_resource(name: str) -> str:
        try:
            return read_skill_markdown(name)
        except Exception as exc:
            raise _to_resource_error(exc) from None


__all__ = [
    "build_about_markdown",
    "build_copilot_schema",
    "build_policy_markdown",
    "build_sss_schema",
    "list_skills",
    "locate_skills_dir",
    "read_skill_markdown",
    "read_skills_index_markdown",
    "read_uri_paginated",
    "register_resources",
    "resolve_maa_uri",
]
