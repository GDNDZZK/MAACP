# SPDX-License-Identifier: AGPL-3.0-only
"""End-to-end MCP integration test via `build_app(settings)` and FastMCP in-memory Client.

Exercises the complete wired stack:
`instance_connect` -> `maa_task_schema` -> `maa_run` -> `run_wait` -> `device_control`
-> `copilot_validate` -> `infra_validate` -> `box_query` -> `depot_export`
-> `stage_catalog` -> `item_lookup` -> `ref_read` -> MCP Resources -> `instance_disconnect`.
"""

from __future__ import annotations

import base64
import json
from pathlib import Path
from typing import Any

import pytest
from fastmcp import Client

from maacp.config import Settings
from maacp.daemon.app import build_app
from maacp.tasks.policy import POLICY_STONE_GACHA
from maacp.worker.main import ENV_CORE_BACKEND

FIXTURES_DIR = Path(__file__).resolve().parents[1] / "fixtures"


def _payload(res: Any) -> dict[str, Any]:
    if res.structured_content is not None:
        return dict(res.structured_content)
    text = getattr(res.content[0], "text", "")
    parsed = json.loads(text)
    assert isinstance(parsed, dict)
    return parsed


def _write_local_gamedata_resources(settings: Settings) -> None:
    """Seed minimal local `item_index.json` and `stages.json` for gamedata tools."""
    res_root = settings.paths.core_version_dir("v6.23.5") / "resource"
    res_root.mkdir(parents=True, exist_ok=True)
    (settings.paths.core_current_json).write_text(
        json.dumps({"tag": "v6.23.5", "path": "versions/v6.23.5"}),
        encoding="utf-8",
    )
    (res_root / "item_index.json").write_text(
        json.dumps(
            {
                "30012": {"name": "固源岩", "classifyType": "MATERIAL", "sortId": 1001},
                "30022": {"name": "糖", "classifyType": "MATERIAL", "sortId": 1002},
                "30062": {"name": "装置", "classifyType": "MATERIAL", "sortId": 1003},
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    (res_root / "stages.json").write_text(
        json.dumps(
            {
                "main_01-07": {
                    "code": "1-7",
                    "stageId": "main_01-07",
                    "name": "暴君",
                    "category": "main",
                    "drop_hint": "固源岩",
                }
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )


async def test_mcp_full_end_to_end_workflow(
    test_settings: Settings,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _write_local_gamedata_resources(test_settings)
    # Run real worker subprocesses backed by FakeBackend OperBox scenario first
    monkeypatch.setenv(ENV_CORE_BACKEND, "fake:OperBox/success")

    mcp, services = build_app(test_settings, mode="standalone")
    try:
        async with Client(mcp) as client:
            # 1. instance_connect (real worker subprocess with FakeBackend)
            conn = _payload(
                await client.call_tool(
                    "instance_connect",
                    {"address": "127.0.0.1:16384", "instance_id": "mumu-e2e"},
                )
            )
            assert conn["ok"] is True
            assert conn["instance_id"] == "mumu-e2e"
            assert conn["state"] == "Idle"
            assert isinstance(conn["worker_pid"], int)

            # 2. instance_status
            st = _payload(
                await client.call_tool("instance_status", {"instance_id": "mumu-e2e"})
            )
            assert st["ok"] is True
            assert len(st["instances"]) == 1
            assert st["instances"][0]["state"] == "Idle"

            # 3. maa_task_schema
            schema_idx = _payload(await client.call_tool("maa_task_schema", {"type": "*"}))
            assert len(schema_idx["tasks"]) == 20
            fight_schema = _payload(await client.call_tool("maa_task_schema", {"type": "Fight"}))
            assert "stage" in fight_schema["immutable_fields"]
            assert "times" in fight_schema["runtime_mutable_fields"]

            # 4. maa_run(OperBox) -> persists Box snapshot into RefStore & updates latest_refs
            box_run = _payload(
                await client.call_tool(
                    "maa_run",
                    {"instance_id": "mumu-e2e", "type": "OperBox", "params": {}, "wait_s": 10.0},
                )
            )
            assert box_run["ok"] is True
            assert box_run["done"] is True
            assert box_run["state"] == "succeeded"
            run_id = box_run["run_id"]
            box_ref = box_run["summary"]["OperBox"]["box_ref"]
            assert isinstance(box_ref, str) and box_ref.startswith("box_")

            # 5. run_wait on completed run
            waited = _payload(
                await client.call_tool("run_wait", {"run_id": run_id, "timeout_s": 0.0})
            )
            assert waited["done"] is True
            assert waited["summary"]["OperBox"]["owned"] == 3

            # 6. device_control (click + wait + screenshot -> multi-content with ImageContent)
            dc_res = await client.call_tool(
                "device_control",
                {
                    "instance_id": "mumu-e2e",
                    "commands": "click 640 360\nwait 10\nscreenshot",
                    "image_format": "jpeg",
                },
            )
            assert dc_res.is_error is False
            assert len(dc_res.content) == 3
            log_text = getattr(dc_res.content[0], "text", "")
            assert "✓ click 640 360" in log_text
            assert "✓ screenshot" in log_text
            dc_meta = json.loads(getattr(dc_res.content[1], "text", ""))
            assert dc_meta["ok"] is True
            assert dc_meta["executed"] == 3
            assert len(dc_meta["frames"]) == 1
            assert dc_meta["frames"][0]["resource_uri"] == "maa://instance/mumu-e2e/screenshot"
            assert getattr(dc_res.content[2], "mimeType", None) == "image/jpeg"
            decoded_img = base64.b64decode(getattr(dc_res.content[2], "data", ""))
            assert decoded_img.startswith(b"\xff\xd8\xff")

            # 7. Switch to a second instance backed by Depot/success to produce a real Depot ref
            assert services.instance_manager is not None
            await services.instance_manager.connect(
                address="127.0.0.1:16416",
                instance_id="mumu-depot",
                backend="fake:Depot/success",
            )
            depot_run = _payload(
                await client.call_tool(
                    "maa_run",
                    {"instance_id": "mumu-depot", "type": "Depot", "params": {}, "wait_s": 10.0},
                )
            )
            assert depot_run["done"] is True
            depot_ref = depot_run["summary"]["Depot"]["depot_ref"]
            assert isinstance(depot_ref, str) and depot_ref.startswith("depot_")

            # 8. copilot_validate (valid + invalid)
            valid_cop = json.loads((FIXTURES_DIR / "copilot" / "valid_v3.json").read_text("utf-8"))
            cop_val = _payload(
                await client.call_tool("copilot_validate", {"json": valid_cop, "kind": "copilot"})
            )
            assert cop_val["ok"] is True
            assert cop_val["valid"] is True
            copilot_ref = cop_val["copilot_ref"]
            assert isinstance(copilot_ref, str) and copilot_ref.startswith("cop_")

            invalid_cop = json.loads(
                (FIXTURES_DIR / "copilot" / "invalid_action_type.json").read_text("utf-8")
            )
            cop_bad = _payload(await client.call_tool("copilot_validate", {"json": invalid_cop}))
            assert cop_bad["ok"] is True
            assert cop_bad["valid"] is False
            assert len(cop_bad["reasons"]) >= 1

            # 9. infra_validate
            valid_infra = json.loads(
                (FIXTURES_DIR / "infra" / "valid_schedule.json").read_text("utf-8")
            )
            infra_val = _payload(await client.call_tool("infra_validate", {"json": valid_infra}))
            assert infra_val["ok"] is True
            assert infra_val["valid"] is True
            infra_ref = infra_val["infra_ref"]
            assert isinstance(infra_ref, str) and infra_ref.startswith("infra_")

            # 10. box_query (using latest:<instance_id> and explicit box_ref)
            bq = _payload(
                await client.call_tool(
                    "box_query",
                    {"box_ref": "latest:mumu-e2e", "rarity": [6], "owned": True},
                )
            )
            assert bq["ok"] is True
            assert bq["box_ref"] == box_ref
            assert bq["total"] == 1
            assert bq["items"][0]["name"] == "银灰"

            # 11. depot_export (arkplanner & csv)
            dep_ark = _payload(
                await client.call_tool(
                    "depot_export",
                    {"depot_ref": "latest:mumu-depot", "format": "arkplanner", "output": "inline"},
                )
            )
            assert dep_ark["ok"] is True
            assert dep_ark["format"] == "arkplanner"
            assert dep_ark["item_kinds"] == 3
            assert dep_ark["content"]["@type"] == "@penguin-statistics/depot"

            dep_csv = _payload(
                await client.call_tool(
                    "depot_export",
                    {"depot_ref": depot_ref, "format": "csv", "output": "inline"},
                )
            )
            assert dep_csv["ok"] is True
            assert "item_id,name,count" in dep_csv["content"]

            # 12. stage_catalog & item_lookup
            sc = _payload(await client.call_tool("stage_catalog", {"query": "1-7"}))
            assert sc["ok"] is True
            assert any(it["code"] == "1-7" for it in sc["items"])

            il = _payload(await client.call_tool("item_lookup", {"query": "固源岩"}))
            assert il["ok"] is True
            assert il["items"][0]["item_id"] == "30012"

            # 13. ref_read across box, depot, copilot, run log, skills
            rr_box = _payload(
                await client.call_tool(
                    "ref_read",
                    {"uri": "maa://box/latest:mumu-e2e", "offset": 0, "limit": 2},
                )
            )
            assert rr_box["ok"] is True
            assert rr_box["total"] == 4
            assert len(rr_box["items"]) == 2
            assert rr_box["next_offset"] == 2

            rr_cop = _payload(
                await client.call_tool(
                    "ref_read",
                    {"uri": f"maa://copilot/{copilot_ref}", "offset": 0, "limit": 4},
                )
            )
            assert rr_cop["ok"] is True
            assert len(rr_cop["items"]) == 4

            # 14. Read MCP Resources end-to-end
            policy_text = getattr((await client.read_resource("maa://policy"))[0], "text", "")
            assert POLICY_STONE_GACHA in policy_text

            run_res = json.loads(
                getattr((await client.read_resource(f"maa://run/{run_id}"))[0], "text", "")
            )
            assert run_res["run_id"] == run_id
            assert run_res["state"] == "succeeded"

            run_events = getattr(
                (await client.read_resource(f"maa://run/{run_id}/events"))[0], "text", ""
            )
            assert run_events.strip() != ""

            run_log = getattr(
                (await client.read_resource(f"maa://run/{run_id}/log"))[0], "text", ""
            )
            assert isinstance(run_log, str)

            inst_shot = await client.read_resource("maa://instance/mumu-e2e/screenshot")
            shot_blob = getattr(inst_shot[0], "blob", "")
            assert base64.b64decode(shot_blob).startswith(b"\xff\xd8\xff")

            infra_res = json.loads(
                getattr((await client.read_resource(f"maa://infra/{infra_ref}"))[0], "text", "")
            )
            assert len(infra_res["plans"]) == 2

            skill_res = getattr(
                (await client.read_resource("maa://skills/maacp-policy"))[0], "text", ""
            )
            assert POLICY_STONE_GACHA in skill_res

            # 15. instance_disconnect
            disc = _payload(
                await client.call_tool(
                    "instance_disconnect",
                    {"instance_id": "mumu-e2e", "forget": True},
                )
            )
            assert disc["ok"] is True
            assert disc["state"] == "Disconnected"
    finally:
        if services.instance_manager is not None:
            await services.instance_manager.shutdown_all()
        await services.aclose()


async def test_mcp_device_control_running_cached_vs_busy(
    tmp_path: Path,
    test_settings: Settings,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Verify Running instance allows `device_control(screenshot)` cached=True and rejects click."""
    slow_file = tmp_path / "slow.jsonl"
    slow_file.write_text(
        "\n".join(
            json.dumps(ev)
            for ev in [
                {"msg": 10001, "details": {"taskid": 1, "taskchain": "Fight"}, "delay_ms": 0},
                {"msg": 10002, "details": {"taskid": 1, "taskchain": "Fight"}, "delay_ms": 2000},
                {"msg": 3, "details": {"taskid": 1, "taskchain": "Fight"}, "delay_ms": 0},
            ]
        )
        + "\n",
        encoding="utf-8",
    )
    monkeypatch.setenv(ENV_CORE_BACKEND, f"fake:{slow_file}")

    mcp, services = build_app(test_settings, mode="standalone")
    try:
        async with Client(mcp) as client:
            await client.call_tool(
                "instance_connect",
                {"address": "127.0.0.1:16384", "instance_id": "mumu-busy"},
            )
            started = _payload(
                await client.call_tool(
                    "maa_run",
                    {"instance_id": "mumu-busy", "type": "Fight", "params": {}, "wait_s": 0.0},
                )
            )
            run_id = started["run_id"]
            assert started["done"] is False

            # Read-only screenshot during Running succeeds with cached=True
            shot_res = await client.call_tool(
                "device_control",
                {"instance_id": "mumu-busy", "commands": "screenshot"},
            )
            assert shot_res.is_error is False
            shot_meta = json.loads(getattr(shot_res.content[1], "text", ""))
            assert shot_meta["ok"] is True
            assert shot_meta["frames"][0]["cached"] is True

            # Write command during Running is atomically rejected with BUSY{run_id}
            busy_res = await client.call_tool(
                "device_control",
                {"instance_id": "mumu-busy", "commands": "screenshot\nclick 100 100"},
                raise_on_error=False,
            )
            assert busy_res.is_error is True
            busy_err = json.loads(getattr(busy_res.content[0], "text", ""))
            assert busy_err["ok"] is False
            assert busy_err["error"]["code"] == "BUSY"
            assert busy_err["error"]["details"]["run_id"] == run_id

            # Stop the run cleanly via run_stop
            stopped = _payload(await client.call_tool("run_stop", {"run_id": run_id}))
            assert stopped["state"] == "stopped"
    finally:
        if services.instance_manager is not None:
            await services.instance_manager.shutdown_all()
        await services.aclose()
