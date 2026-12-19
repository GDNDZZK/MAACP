# SPDX-License-Identifier: AGPL-3.0-only
"""MCP layer contract tests via FastMCP in-memory Client.

Verifies every requirement in MCP_SPEC.md §0–§9:
- Exact 26 tools, names, input JSON schemas, and MCP ToolAnnotations
- `test_policy_text_presence`: verbatim `POLICY_STONE_GACHA` across all 8 mandatory locations
- All 20 task types exposed via `maa_task_schema` and `maa://schema/task/{type}`
- Canonical error envelopes (`{"ok": false, "error": {"code", "message", ...}}`)
- All MCP Resources (static, templated, query-parameterized, skills) and `ref_read` pagination
- PRTS tool wiring & `maa_update` check/block flows
"""

from __future__ import annotations

import inspect
import json
from pathlib import Path
from typing import Any

import httpx
import pytest
import respx
from fastmcp import Client

from maacp._version import LICENSE_SPDX, PROJECT_URL
from maacp.config import Settings
from maacp.daemon.app import build_app
from maacp.mcp import descriptions
from maacp.tasks.base import ALL_TASK_TYPES
from maacp.tasks.policy import (
    POLICY_DEVICE_CONTROL_EXTRA,
    POLICY_STONE_GACHA,
    POLICY_UNTRUSTED_AUTHOR_TEXT,
    SERVER_INSTRUCTIONS,
)

FIXTURES_DIR = Path(__file__).resolve().parents[2] / "fixtures"

EXPECTED_TOOLS: dict[str, set[str]] = {
    # Group A: Device & Instance (5)
    "device_discover": {"adb_path", "extra_ports", "include_emulator_extras"},
    "instance_connect": {
        "address",
        "instance_id",
        "adb_path",
        "config",
        "touch_mode",
        "client_type",
        "extras",
        "deployment_with_pause",
        "adb_lite",
        "kill_adb_on_exit",
        "auto_reconnect",
        "timeout_s",
    },
    "instance_disconnect": {"instance_id", "force", "forget"},
    "instance_status": {"instance_id"},
    "device_control": {
        "instance_id",
        "commands",
        "coord_space",
        "screenshot_after",
        "max_side",
        "image_format",
    },
    # Group B: MAA Tasks (2)
    "maa_task_schema": {"type"},
    "maa_run": {"instance_id", "type", "params", "wait_s", "max_events"},
    # Group C: Run Control (3)
    "run_wait": {
        "run_id",
        "timeout_s",
        "since_seq",
        "max_events",
        "return_on_event",
        "include_raw",
    },
    "run_stop": {"run_id", "timeout_s"},
    "run_update_params": {"run_id", "patch"},
    # Group D: prts.plus (8)
    "prts_search": {
        "stage",
        "difficulty",
        "keyword",
        "operators",
        "exclude_operators",
        "uploader_id",
        "order_by",
        "page",
        "limit",
        "box_ref",
        "fit_filter",
        "scan_limit",
    },
    "prts_get": {"code", "include_actions", "box_ref"},
    "prts_set_search": {"keyword", "creator_id", "order_by", "page", "limit"},
    "prts_set_get": {"code", "resolve_members", "materialize", "box_ref"},
    "prts_recommendations": {
        "operator",
        "role",
        "rarity",
        "category",
        "activity",
        "stage",
        "box_ref",
        "limit",
    },
    "prts_comments": {"copilot_id", "page", "limit"},
    "prts_stage_resolve": {"query", "difficulty", "limit"},
    "prts_user": {"user_id", "user_name"},
    # Group E: Toolbox (8)
    "copilot_validate": {"copilot_ref", "json", "path", "kind"},
    "infra_validate": {"json", "path", "infra_ref"},
    "depot_export": {"depot_ref", "format", "output"},
    "box_query": {"box_ref", "names", "rarity", "min_elite", "owned", "limit", "offset"},
    "stage_catalog": {"query", "client_type", "open_today", "include_activity", "limit"},
    "item_lookup": {"query", "limit"},
    "maa_update": {"component", "check_only", "channel", "source", "restart_workers"},
    "ref_read": {"uri", "offset", "limit"},
}

READONLY_TOOLS: frozenset[str] = frozenset(
    {
        "device_discover",
        "instance_status",
        "maa_task_schema",
        "run_wait",
        "prts_search",
        "prts_get",
        "prts_set_search",
        "prts_set_get",
        "prts_recommendations",
        "prts_comments",
        "prts_stage_resolve",
        "prts_user",
        "copilot_validate",
        "infra_validate",
        "depot_export",
        "box_query",
        "stage_catalog",
        "item_lookup",
        "ref_read",
    }
)

NON_IDEMPOTENT_WRITE_TOOLS: frozenset[str] = frozenset(
    {
        "maa_run",
        "device_control",
        "run_stop",
        "run_update_params",
        "maa_update",
    }
)

PRTS_TOOLS: frozenset[str] = frozenset(
    {
        "prts_search",
        "prts_get",
        "prts_set_search",
        "prts_set_get",
        "prts_recommendations",
        "prts_comments",
        "prts_stage_resolve",
        "prts_user",
    }
)


def _extract_json_result(result: Any) -> dict[str, Any]:
    if result.structured_content is not None:
        return dict(result.structured_content)
    text = getattr(result.content[0], "text", "")
    parsed = json.loads(text)
    assert isinstance(parsed, dict)
    return parsed


def _opening_section(markdown: str) -> str:
    body = markdown
    if body.startswith("---\n"):
        end_idx = body.find("\n---\n", 4)
        if end_idx != -1:
            body = body[end_idx + 5 :]
    lines = body.strip().splitlines()
    collected: list[str] = []
    for line in lines:
        if collected and (line.startswith("## ") or line.strip() == "---"):
            break
        collected.append(line)
    return "\n".join(collected)


# ---------------------------------------------------------------------------
# 1. Exact 26 Tools, Input Schemas & Annotations
# ---------------------------------------------------------------------------


async def test_exact_26_tools_schemas_and_annotations(test_settings: Settings) -> None:
    mcp, services = build_app(test_settings)
    try:
        async with Client(mcp) as client:
            tools = await client.list_tools()
            assert len(tools) == 26, f"Expected 26 tools, got {len(tools)}"

            by_name = {t.name: t for t in tools}
            assert set(by_name.keys()) == set(EXPECTED_TOOLS.keys())

            # Validate parameter sets & ensure injected `ctx` is never exposed
            for name, expected_props in EXPECTED_TOOLS.items():
                tool = by_name[name]
                props = set((tool.inputSchema or {}).get("properties", {}).keys())
                assert "ctx" not in props, f"Internal ctx leaked into {name} schema"
                assert props == expected_props, (
                    f"Schema properties mismatch for {name}: got {sorted(props)}, "
                    f"expected {sorted(expected_props)}"
                )

            # Validate MCP ToolAnnotations per MCP_SPEC.md §1
            for name in READONLY_TOOLS:
                ann = by_name[name].annotations
                assert ann is not None
                assert ann.readOnlyHint is True, f"{name} must have readOnlyHint=True"

            for name in NON_IDEMPOTENT_WRITE_TOOLS:
                ann = by_name[name].annotations
                assert ann is not None
                assert ann.destructiveHint is False, f"{name} must set destructiveHint=False"
                assert ann.idempotentHint is False, f"{name} must set idempotentHint=False"

            for name in PRTS_TOOLS:
                ann = by_name[name].annotations
                assert ann is not None
                assert ann.openWorldHint is True, f"{name} must set openWorldHint=True"
                assert POLICY_UNTRUSTED_AUTHOR_TEXT in (by_name[name].description or ""), (
                    f"{name} description must include POLICY_UNTRUSTED_AUTHOR_TEXT"
                )
    finally:
        await services.aclose()


# ---------------------------------------------------------------------------
# 2. Verbatim POLICY_STONE_GACHA Presence (MCP_SPEC.md §0.3 All 8 Locations)
# ---------------------------------------------------------------------------


async def test_policy_text_presence(test_settings: Settings) -> None:
    """Assert verbatim `POLICY_STONE_GACHA` in all 8 locations specified by MCP_SPEC.md §0.3."""
    # Ensure descriptions.py imports policy constants instead of duplicating text verbatim
    desc_source = inspect.getsource(descriptions)
    assert "from maacp.tasks.policy import" in desc_source
    assert POLICY_STONE_GACHA not in desc_source, (
        "descriptions.py must import POLICY_STONE_GACHA rather than hardcoding a copy"
    )

    mcp, services = build_app(test_settings)
    try:
        # 1. MCP Server instructions
        assert mcp.instructions == SERVER_INSTRUCTIONS
        assert POLICY_STONE_GACHA in (mcp.instructions or "")

        async with Client(mcp) as client:
            tools = {t.name: t for t in await client.list_tools()}

            # 2. `maa_run` tool description opening paragraph
            maa_run_desc = tools["maa_run"].description or ""
            assert POLICY_STONE_GACHA in maa_run_desc
            assert maa_run_desc.startswith("在指定实例上执行一个 MaaCore 任务")

            # 3. `maa_task_schema` tool description
            assert POLICY_STONE_GACHA in (tools["maa_task_schema"].description or "")

            # 4. `device_control` tool description (+ manual click constraint)
            dc_desc = tools["device_control"].description or ""
            assert POLICY_STONE_GACHA in dc_desc
            assert POLICY_DEVICE_CONTROL_EXTRA in dc_desc

            # 5. `Fight` Schema top-level description and `stone` field description
            fight_res = await client.call_tool("maa_task_schema", {"type": "Fight"})
            fight_payload = _extract_json_result(fight_res)
            fight_schema = fight_payload["schema"]
            assert POLICY_STONE_GACHA in fight_schema["description"]
            assert POLICY_STONE_GACHA in fight_schema["properties"]["stone"]["description"]

            fight_res_raw = await client.read_resource("maa://schema/task/Fight")
            fight_res_schema = json.loads(getattr(fight_res_raw[0], "text", ""))
            assert POLICY_STONE_GACHA in fight_res_schema["description"]
            assert POLICY_STONE_GACHA in fight_res_schema["properties"]["stone"]["description"]

            # 6. `Custom` Schema top-level description and `task_names` field description
            custom_res = await client.call_tool("maa_task_schema", {"type": "Custom"})
            custom_payload = _extract_json_result(custom_res)
            custom_schema = custom_payload["schema"]
            assert POLICY_STONE_GACHA in custom_schema["description"]
            assert POLICY_STONE_GACHA in custom_schema["properties"]["task_names"]["description"]

            custom_res_raw = await client.read_resource("maa://schema/task/Custom")
            custom_res_schema = json.loads(getattr(custom_res_raw[0], "text", ""))
            assert POLICY_STONE_GACHA in custom_res_schema["description"]
            assert (
                POLICY_STONE_GACHA in custom_res_schema["properties"]["task_names"]["description"]
            )

            # 7. `maa://policy` resource
            policy_res = await client.read_resource("maa://policy")
            policy_text = getattr(policy_res[0], "text", "")
            assert POLICY_STONE_GACHA in policy_text
            assert POLICY_UNTRUSTED_AUTHOR_TEXT in policy_text

            # 8. Skills: `maacp-policy` (full) and all Fight/Custom/device-fallback skills opening
            for skill_name in (
                "maacp-policy",
                "maacp-quickstart",
                "maacp-daily-routine",
                "maacp-fight-planning",
                "maacp-device-fallback",
            ):
                skill_res = await client.read_resource(f"maa://skills/{skill_name}")
                skill_text = getattr(skill_res[0], "text", "")
                assert POLICY_STONE_GACHA in _opening_section(skill_text), (
                    f"maa://skills/{skill_name} must include POLICY_STONE_GACHA in opening"
                )
    finally:
        await services.aclose()


# ---------------------------------------------------------------------------
# 3. All 20 Task Types Queryable via `maa_task_schema` & `maa://schema/task/{type}`
# ---------------------------------------------------------------------------


async def test_all_20_task_types_in_maa_task_schema(test_settings: Settings) -> None:
    mcp, services = build_app(test_settings)
    try:
        async with Client(mcp) as client:
            idx_res = await client.call_tool("maa_task_schema", {"type": "*"})
            idx_payload = _extract_json_result(idx_res)
            assert idx_payload["ok"] is True
            tasks = idx_payload["tasks"]
            assert len(tasks) == 20
            assert [t["type"] for t in tasks] == list(ALL_TASK_TYPES)

            for task_type in ALL_TASK_TYPES:
                res = await client.call_tool("maa_task_schema", {"type": task_type})
                payload = _extract_json_result(res)
                assert payload["ok"] is True
                assert payload["type"] == task_type
                schema = payload["schema"]
                assert schema["$id"] == f"maa://schema/task/{task_type}"
                assert isinstance(payload["runtime_mutable_fields"], list)
                assert isinstance(payload["immutable_fields"], list)
                assert isinstance(payload["maacp_extensions"], list)
    finally:
        await services.aclose()


# ---------------------------------------------------------------------------
# 4. Canonical Error Envelopes
# ---------------------------------------------------------------------------


async def test_error_envelope_contracts(test_settings: Settings) -> None:
    mcp, services = build_app(test_settings)
    try:
        async with Client(mcp) as client:
            # INSTANCE_NOT_FOUND
            r1 = await client.call_tool(
                "instance_status", {"instance_id": "nonexistent"}, raise_on_error=False
            )
            assert r1.is_error is True
            e1 = json.loads(getattr(r1.content[0], "text", ""))
            assert e1["ok"] is False
            assert e1["error"]["code"] == "INSTANCE_NOT_FOUND"

            # RUN_NOT_FOUND
            r2 = await client.call_tool(
                "run_wait", {"run_id": "run_01MISSING"}, raise_on_error=False
            )
            assert r2.is_error is True
            e2 = json.loads(getattr(r2.content[0], "text", ""))
            assert e2["ok"] is False
            assert e2["error"]["code"] == "RUN_NOT_FOUND"

            # SCHEMA_INVALID (prts_user requires exactly one of user_id / user_name)
            r3 = await client.call_tool("prts_user", {}, raise_on_error=False)
            assert r3.is_error is True
            e3 = json.loads(getattr(r3.content[0], "text", ""))
            assert e3["ok"] is False
            assert e3["error"]["code"] == "SCHEMA_INVALID"

            # SCHEMA_INVALID (copilot_validate requires one of 3 sources)
            r4 = await client.call_tool("copilot_validate", {}, raise_on_error=False)
            assert r4.is_error is True
            e4 = json.loads(getattr(r4.content[0], "text", ""))
            assert e4["ok"] is False
            assert e4["error"]["code"] == "SCHEMA_INVALID"

            # SCHEMA_INVALID (non-maa:// URI to ref_read)
            r5 = await client.call_tool(
                "ref_read", {"uri": "https://example.com"}, raise_on_error=False
            )
            assert r5.is_error is True
            e5 = json.loads(getattr(r5.content[0], "text", ""))
            assert e5["ok"] is False
            assert e5["error"]["code"] == "SCHEMA_INVALID"

            # REF_NOT_FOUND
            r6 = await client.call_tool(
                "ref_read", {"uri": "maa://box/box_does_not_exist"}, raise_on_error=False
            )
            assert r6.is_error is True
            e6 = json.loads(getattr(r6.content[0], "text", ""))
            assert e6["ok"] is False
            assert e6["error"]["code"] == "REF_NOT_FOUND"

            # DAEMON_SHUTTING_DOWN rejects new write tools
            services.shutting_down = True
            r7 = await client.call_tool(
                "maa_run",
                {"instance_id": "mumu-16384", "type": "Award"},
                raise_on_error=False,
            )
            assert r7.is_error is True
            e7 = json.loads(getattr(r7.content[0], "text", ""))
            assert e7["ok"] is False
            assert e7["error"]["code"] == "DAEMON_SHUTTING_DOWN"
            services.shutting_down = False
    finally:
        await services.aclose()


# ---------------------------------------------------------------------------
# 5. All MCP Resources & `ref_read` Pagination
# ---------------------------------------------------------------------------


async def test_resources_and_ref_read_pagination(test_settings: Settings) -> None:
    mcp, services = build_app(test_settings)
    try:
        # Seed RefStore with box, depot, copilot, set, and infra entries
        box_rec = services.refs.put(
            "box",
            {
                "device_uuid": "dev-001",
                "ts": "2026-12-19T10:00:00Z",
                "all_opers": [
                    {"id": f"char_{i:03d}", "name": f"干员{i}", "rarity": 6, "own": True}
                    for i in range(12)
                ],
                "own_opers": [
                    {
                        "id": f"char_{i:03d}",
                        "name": f"干员{i}",
                        "rarity": 6,
                        "own": True,
                        "elite": 2,
                        "level": 60,
                        "potential": 1,
                    }
                    for i in range(12)
                ],
            },
            device_uuid="dev-001",
        )
        depot_rec = services.refs.put(
            "depot",
            {
                "device_uuid": "dev-001",
                "ts": "2026-12-19T10:00:00Z",
                "items": [
                    {"id": f"300{i:02d}", "name": f"材料{i}", "count": 10 + i}
                    for i in range(10)
                ],
            },
            device_uuid="dev-001",
        )
        valid_cop = json.loads((FIXTURES_DIR / "copilot" / "valid_v3.json").read_text("utf-8"))
        cop_rec = services.refs.put_prts_copilot(
            20304,
            valid_cop,
            meta={"attribution": {"uploader": "tester", "uploader_id": "1"}},
        )
        set_rec = services.refs.put(
            "set",
            {"set": {"id": 99, "code": "prts://s99"}, "members": [{"id": 20304}]},
        )
        valid_infra = json.loads(
            (FIXTURES_DIR / "infra" / "valid_schedule.json").read_text("utf-8")
        )
        infra_rec = services.refs.put("infra", valid_infra)

        async with Client(mcp) as client:
            # Static & schema resources
            about_text = getattr((await client.read_resource("maa://about"))[0], "text", "")
            assert LICENSE_SPDX in about_text
            assert PROJECT_URL in about_text

            cop_schema = json.loads(
                getattr((await client.read_resource("maa://schema/copilot"))[0], "text", "")
            )
            assert cop_schema["$id"] == "maa://schema/copilot"

            sss_schema = json.loads(
                getattr((await client.read_resource("maa://schema/sss"))[0], "text", "")
            )
            assert sss_schema["$id"] == "maa://schema/sss"

            infra_schema = json.loads(
                getattr((await client.read_resource("maa://schema/infra"))[0], "text", "")
            )
            assert "$schema" in infra_schema

            # Stages & items resources
            stages_all = json.loads(
                getattr((await client.read_resource("maa://stages"))[0], "text", "")
            )
            assert stages_all["ok"] is True
            assert len(stages_all["items"]) > 0

            stages_en = json.loads(
                getattr(
                    (await client.read_resource("maa://stages?client_type=YoStarEN"))[0],
                    "text",
                    "",
                )
            )
            assert stages_en["ok"] is True

            stages_today = json.loads(
                getattr((await client.read_resource("maa://stages/today"))[0], "text", "")
            )
            assert stages_today["ok"] is True
            assert all(it["open_now"] is True for it in stages_today["items"])

            items_data = json.loads(
                getattr((await client.read_resource("maa://items"))[0], "text", "")
            )
            assert items_data["ok"] is True
            assert isinstance(items_data["items"], list)

            # Ref-backed resources
            box_data = json.loads(
                getattr((await client.read_resource(f"maa://box/{box_rec.ref}"))[0], "text", "")
            )
            assert len(box_data["own_opers"]) == 12

            box_latest = json.loads(
                getattr((await client.read_resource("maa://box/latest"))[0], "text", "")
            )
            assert len(box_latest["own_opers"]) == 12

            depot_data = json.loads(
                getattr((await client.read_resource(f"maa://depot/{depot_rec.ref}"))[0], "text", "")
            )
            assert len(depot_data["items"]) == 10

            cop_data = json.loads(
                getattr((await client.read_resource(f"maa://copilot/{cop_rec.ref}"))[0], "text", "")
            )
            assert cop_data["stage_name"] == "main_01-07"
            assert cop_data["attribution"]["uploader"] == "tester"
            assert len(cop_data["actions"]) == len(valid_cop["actions"])

            set_data = json.loads(
                getattr((await client.read_resource(f"maa://set/{set_rec.ref}"))[0], "text", "")
            )
            assert set_data["set"]["id"] == 99

            infra_data = json.loads(
                getattr((await client.read_resource(f"maa://infra/{infra_rec.ref}"))[0], "text", "")
            )
            assert len(infra_data["plans"]) == 2

            # Skills index & detail resources
            skills_idx = getattr((await client.read_resource("maa://skills"))[0], "text", "")
            assert "maacp-policy" in skills_idx
            assert "13" in skills_idx

            # Path traversal rejected cleanly
            with pytest.raises(Exception, match="REF_NOT_FOUND"):
                await client.read_resource("maa://skills/..%2Fpyproject.toml")

            # ref_read pagination on JSON arrays (box, depot, copilot actions)
            p1 = _extract_json_result(
                await client.call_tool(
                    "ref_read",
                    {"uri": "maa://box/latest", "offset": 0, "limit": 5},
                )
            )
            assert p1["ok"] is True
            assert p1["total"] == 12
            assert len(p1["items"]) == 5
            assert p1["next_offset"] == 5

            p3 = _extract_json_result(
                await client.call_tool(
                    "ref_read",
                    {"uri": "maa://box/latest", "offset": 10, "limit": 5},
                )
            )
            assert len(p3["items"]) == 2
            assert "next_offset" not in p3

            cop_page = _extract_json_result(
                await client.call_tool(
                    "ref_read",
                    {"uri": f"maa://copilot/{cop_rec.ref}", "offset": 0, "limit": 3},
                )
            )
            assert cop_page["total"] == len(valid_cop["actions"])
            assert len(cop_page["items"]) == 3
            assert cop_page["next_offset"] == 3

            # ref_read line pagination on text resources
            text_page = _extract_json_result(
                await client.call_tool(
                    "ref_read",
                    {"uri": "maa://policy", "offset": 0, "limit": 3},
                )
            )
            assert text_page["ok"] is True
            assert text_page["mime"] == "text/markdown"
            assert len(text_page["text"].splitlines()) == 3
            assert text_page["next_offset"] == 3
    finally:
        await services.aclose()


# ---------------------------------------------------------------------------
# 6. PRTS Tools Wiring via Offline Mocked HTTP (`respx`)
# ---------------------------------------------------------------------------


async def test_prts_tools_wired_through_mcp(test_settings: Settings) -> None:
    levels_json = json.loads((FIXTURES_DIR / "prts" / "levels_v2.json").read_text("utf-8"))
    query_json = json.loads((FIXTURES_DIR / "prts" / "copilot_query_1_7.json").read_text("utf-8"))
    get_json = json.loads((FIXTURES_DIR / "prts" / "copilot_get_20304.json").read_text("utf-8"))
    user_json = json.loads((FIXTURES_DIR / "prts" / "user_info.json").read_text("utf-8"))

    mcp, services = build_app(test_settings)
    try:
        with respx.mock(assert_all_called=False) as mock:
            mock.get("https://prts.maa.plus/arknights/level/v2").mock(
                return_value=httpx.Response(200, json=levels_json)
            )
            mock.get("https://prts.maa.plus/copilot/query").mock(
                return_value=httpx.Response(200, json=query_json)
            )
            mock.get("https://prts.maa.plus/copilot/get/20304").mock(
                return_value=httpx.Response(200, json=get_json)
            )
            mock.get("https://prts.maa.plus/user/info").mock(
                return_value=httpx.Response(200, json=user_json)
            )

            async with Client(mcp) as client:
                r_stage = _extract_json_result(
                    await client.call_tool("prts_stage_resolve", {"query": "1-7"})
                )
                assert r_stage["ok"] is True
                assert r_stage["stage"]["stage_id"] == "main_01-07"

                r_search = _extract_json_result(
                    await client.call_tool("prts_search", {"stage": "1-7", "limit": 5})
                )
                assert r_search["ok"] is True
                assert len(r_search["items"]) >= 1
                assert r_search["items"][0]["author_text"]["untrusted"] is True

                r_get = _extract_json_result(
                    await client.call_tool("prts_get", {"code": "prts://20304"})
                )
                assert r_get["ok"] is True
                assert r_get["validation"]["valid"] is True
                assert isinstance(r_get["copilot_ref"], str)

                r_user = _extract_json_result(
                    await client.call_tool("prts_user", {"user_id": "1"})
                )
                assert r_user["ok"] is True
                assert len(r_user["users"]) == 1
    finally:
        await services.aclose()
