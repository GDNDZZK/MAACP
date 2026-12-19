# SPDX-License-Identifier: AGPL-3.0-only
"""Offline contract tests for PrtsService covering all 8 tools and P1–P5 using respx."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import httpx
import pytest
import respx

from maacp.config import PrtsConfig
from maacp.daemon.services import PrtsServiceProtocol
from maacp.errors import ErrorCode, MaacpError, WarningCode
from maacp.paths import Paths
from maacp.prts.cache import PrtsCache
from maacp.prts.client import PrtsClient
from maacp.prts.endpoints import COPYRIGHT_NOTICE
from maacp.prts.service import PrtsService
from maacp.store.db import Database
from maacp.store.refs import RefStore
from maacp.util.ratelimit import AsyncTokenBucket

FIXTURES_DIR = Path(__file__).resolve().parents[1] / "fixtures" / "prts"


def _load_fixture(name: str) -> dict[str, Any]:
    return json.loads((FIXTURES_DIR / name).read_text(encoding="utf-8"))


def _fast_bucket() -> AsyncTokenBucket:
    return AsyncTokenBucket(rate=1000.0, capacity=1000.0)


@pytest.fixture
def sample_box_ref(ref_store: RefStore) -> str:
    rec = ref_store.put(
        "box",
        {
            "device_uuid": "dev-offline",
            "own_opers": [
                {"name": "羽毛笔", "elite": 2, "level": 60, "potential": 3, "rarity": 5},
                {"name": "煌", "elite": 2, "level": 70, "potential": 1, "rarity": 6},
                {"name": "夜莺", "elite": 2, "level": 40, "potential": 1, "rarity": 6},
                {"name": "银灰", "elite": 1, "level": 50, "potential": 1, "rarity": 6},
            ],
        },
        device_uuid="dev-offline",
        meta={"instance_id": "mumu-1"},
    )
    return rec.ref


def _make_service(
    test_db: Database,
    maacp_paths: Paths,
    ref_store: RefStore,
    *,
    copilot_validator: Any = None,
    core_version: str | None = "v6.23.5",
) -> PrtsService:
    cache = PrtsCache(test_db, maacp_paths.prts_cache_dir)
    client = PrtsClient(config=PrtsConfig(), cache=cache, rate_limiter=_fast_bucket())
    return PrtsService(
        client,
        refs=ref_store,
        copilot_validator=copilot_validator,
        core_version_provider=(lambda: core_version) if core_version else None,
    )


def test_prts_service_conforms_to_protocol(
    test_db: Database,
    maacp_paths: Paths,
    ref_store: RefStore,
) -> None:
    svc = _make_service(test_db, maacp_paths, ref_store)
    assert isinstance(svc, PrtsServiceProtocol)


@pytest.mark.asyncio
async def test_prts_search_p2_p3_sanitize_and_box_matching(
    test_db: Database,
    maacp_paths: Paths,
    ref_store: RefStore,
    sample_box_ref: str,
) -> None:
    levels_json = _load_fixture("levels_v2.json")
    query_json = _load_fixture("copilot_query_1_7.json")

    with respx.mock(base_url="https://prts.maa.plus") as router:
        router.get("/arknights/level/v2").mock(return_value=httpx.Response(200, json=levels_json))
        q_route = router.get("/copilot/query").mock(
            return_value=httpx.Response(200, json=query_json)
        )

        svc = _make_service(test_db, maacp_paths, ref_store)
        try:
            res = await svc.prts_search(
                stage="1-7",
                operators=["羽毛笔"],
                exclude_operators=["水陈"],
                box_ref=sample_box_ref,
                limit=10,
            )
        finally:
            await svc.aclose()

    # P2: level_keyword must be canonical stage_id `main_01-07`, never raw `1-7`
    req_params = dict(q_route.calls[0].request.url.params)
    assert req_params["level_keyword"] == "main_01-07"
    assert req_params["operator"] == "羽毛笔,~水陈"
    assert req_params["order_by"] == "hot"

    assert res["ok"] is True
    assert res["stage"]["stage_id"] == "main_01-07"
    # P2: 20999 (main_04-06) dropped as mismatch
    assert res["dropped_mismatch"] == 1
    # P3: 20998 (corrupt JSON) skipped cleanly without crashing
    assert res["content_invalid_count"] == 1
    assert len(res["items"]) == 2
    assert res["notice"] == COPYRIGHT_NOTICE

    # Ranking: 20304 is `full` (羽毛笔 E2 60 >= E2 40), 20305 is `one_missing` (银灰 E1 50 < E2 90)
    first, second = res["items"][0], res["items"][1]
    assert first["id"] == 20304
    assert first["code"] == "prts://20304"
    assert first["legacy_code"] == "maa://20304"
    assert first["url"] == "https://prts.plus/operation/20304"
    assert first["attribution"]["url"] == "https://prts.plus/operation/20304"
    assert first["fit"]["level"] == "full"
    assert "羽毛笔:skill_level" in first["fit"]["unverifiable"]

    assert second["id"] == 20305
    assert second["fit"]["level"] == "one_missing"
    assert second["fit"]["groups_resolved"] == {"任意群奶": "夜莺"}
    # Sanitization stripped zero-width & bidi chars and marked untrusted=True
    assert second["author_text"]["untrusted"] is True
    assert "\u200b" not in second["author_text"]["title"]
    assert "\u202e" not in second["author_text"]["title"]
    assert "\u2066" not in second["author_text"]["details"]
    assert second["attribution"]["uploader"] == "doctor_x"


@pytest.mark.asyncio
async def test_prts_search_ambiguous_stage_skips_upstream_query(
    test_db: Database,
    maacp_paths: Paths,
    ref_store: RefStore,
) -> None:
    levels_json = _load_fixture("levels_v2.json")

    with respx.mock(base_url="https://prts.maa.plus", assert_all_called=False) as router:
        router.get("/arknights/level/v2").mock(return_value=httpx.Response(200, json=levels_json))
        q_route = router.get("/copilot/query").mock(return_value=httpx.Response(500))

        svc = _make_service(test_db, maacp_paths, ref_store)
        try:
            res = await svc.prts_search(stage="EX-1")
        finally:
            await svc.aclose()

    assert res["ok"] is True
    assert res["normalization"]["status"] == "ambiguous"
    assert len(res["normalization"]["candidates"]) == 2
    assert res["items"] == []
    assert len(q_route.calls) == 0


@pytest.mark.asyncio
async def test_prts_get_p1_p3_p4_validator_and_ref_store(
    test_db: Database,
    maacp_paths: Paths,
    ref_store: RefStore,
) -> None:
    get_ok = _load_fixture("copilot_get_20304.json")
    get_404 = _load_fixture("copilot_get_404.json")

    validator_calls: list[dict[str, Any]] = []

    async def fake_validator(payload: dict[str, Any]) -> dict[str, Any]:
        validator_calls.append(payload)
        cleaned = dict(payload)
        cleaned["version"] = 3
        return {
            "valid": True,
            "migrated_from": 2,
            "warnings": [{"code": "MODULE_UNVERIFIED", "message": "test warning"}],
            "reasons": [],
            "cleaned_json": cleaned,
        }

    with respx.mock(base_url="https://prts.maa.plus") as router:
        router.get("/copilot/get/20304").mock(return_value=httpx.Response(200, json=get_ok))
        router.get("/copilot/get/999999999").mock(return_value=httpx.Response(200, json=get_404))
        router.get("/copilot/get/20998").mock(
            return_value=httpx.Response(
                200,
                json={
                    "status_code": 200,
                    "data": {
                        "id": 20998,
                        "uploader": "broken",
                        "uploader_id": "4",
                        "content": "{bad json",
                    },
                },
            )
        )

        svc = _make_service(
            test_db,
            maacp_paths,
            ref_store,
            copilot_validator=fake_validator,
        )
        try:
            # P4: legacy URL input works
            res = await svc.prts_get(
                "https://prts.plus/operation/20304",
                include_actions=True,
            )
            assert res["ok"] is True
            assert res["id"] == 20304
            assert res["code"] == "prts://20304"
            assert res["actions_count"] == 3
            assert len(res["actions"]) == 3
            assert res["validation"]["valid"] is True
            assert res["validation"]["migrated_from"] == 2
            assert res["copilot_ref"] is not None
            assert res["copilot_ref"].startswith("cop_prts_20304_")
            assert len(validator_calls) == 1

            # Verify stored in RefStore with attribution metadata
            rec, stored = ref_store.get(res["copilot_ref"])
            assert rec.meta["prts_id"] == 20304
            assert rec.meta["attribution"]["url"] == "https://prts.plus/operation/20304"
            assert stored["stage_name"] == "main_01-07"

            # P1: HTTP 200 + status_code 404 -> UPSTREAM_NOT_FOUND
            with pytest.raises(MaacpError) as exc_404:
                await svc.prts_get("maa://999999999")
            assert exc_404.value.code == ErrorCode.UPSTREAM_NOT_FOUND

            # P3: Corrupt content marks content_invalid without crashing
            res_bad = await svc.prts_get("prts://20998")
            assert res_bad["ok"] is True
            assert res_bad["content_invalid"] is True
            assert res_bad["validation"]["valid"] is False
            assert res_bad["copilot_ref"] is None
        finally:
            await svc.aclose()


@pytest.mark.asyncio
async def test_prts_set_search_and_set_get_with_materialize(
    test_db: Database,
    maacp_paths: Paths,
    ref_store: RefStore,
) -> None:
    set_query_json = _load_fixture("set_query.json")
    set_get_json = _load_fixture("set_get.json")
    query_1_7 = _load_fixture("copilot_query_1_7.json")
    get_20304 = _load_fixture("copilot_get_20304.json")
    get_404 = _load_fixture("copilot_get_404.json")
    # Build a valid get_20305 payload with actions
    get_20305 = {
        "status_code": 200,
        "data": {
            **query_1_7["data"]["data"][1],
            "content": json.dumps(
                {
                    **json.loads(query_1_7["data"]["data"][1]["content"]),
                    "actions": [{"type": "SpeedUp"}],
                },
                ensure_ascii=False,
            ),
        },
    }

    with respx.mock(base_url="https://prts.maa.plus") as router:
        sq_route = router.post("/set/query").mock(
            return_value=httpx.Response(200, json=set_query_json)
        )
        router.get("/set/get").mock(return_value=httpx.Response(200, json=set_get_json))
        router.get("/copilot/query").mock(
            return_value=httpx.Response(
                200,
                json={
                    "status_code": 200,
                    "data": {
                        "has_next": False,
                        "page": 1,
                        "total": 2,
                        "data": query_1_7["data"]["data"][:2],
                    },
                },
            )
        )
        router.get("/copilot/get/20304").mock(return_value=httpx.Response(200, json=get_20304))
        router.get("/copilot/get/20305").mock(return_value=httpx.Response(200, json=get_20305))
        router.get("/copilot/get/999999999").mock(return_value=httpx.Response(200, json=get_404))

        svc = _make_service(test_db, maacp_paths, ref_store)
        try:
            # 1. set_search: P5 ignores upstream page=1464 and echoes requested page=1
            sq = await svc.prts_set_search(keyword="绿野幻梦", order_by="hot", page=1, limit=10)
            sent_body = json.loads(sq_route.calls[0].request.content.decode("utf-8"))
            assert sent_body == {"page": 1, "limit": 10, "keyword": "绿野幻梦", "order_by": "hot"}
            assert sq["page"] == 1
            assert sq["has_next"] is True
            assert sq["items"][0]["code"] == "prts://s61525"
            assert sq["items"][0]["legacy_code"] == "maa://s61525"
            assert sq["items"][0]["author_text"]["untrusted"] is True
            assert "\u200b" not in sq["items"][0]["author_text"]["description"]

            # 2. set_get with resolve_members + materialize (using legacy maa://61525s code!)
            sg = await svc.prts_set_get("maa://61525s", resolve_members=True, materialize=True)
            assert sg["ok"] is True
            assert sg["set"]["id"] == 61525
            assert len(sg["members"]) == 2
            assert sg["missing_ids"] == [999999999]
            assert sg["set_ref"] is not None
            assert sg["set_ref"].startswith("set_")

            refs_list = sg["copilot_refs"]
            assert len(refs_list) == 3
            assert refs_list[0]["id"] == 20304 and refs_list[0]["valid"] is True
            assert refs_list[0]["copilot_ref"].startswith("cop_prts_20304_")
            assert refs_list[1]["id"] == 20305 and refs_list[1]["valid"] is True
            assert refs_list[2]["id"] == 999999999 and refs_list[2]["copilot_ref"] is None
        finally:
            await svc.aclose()


@pytest.mark.asyncio
async def test_prts_recommendations_v9_filters_and_unsupported_fallback(
    test_db: Database,
    maacp_paths: Paths,
    ref_store: RefStore,
    sample_box_ref: str,
) -> None:
    recs_full = _load_fixture("recommendations.json")
    recs_no_sources = {
        "status_code": 200,
        "data": {
            **recs_full["data"],
            "stages": [],
            "recommendations": [
                {k: v for k, v in item.items() if k != "sources"}
                for item in recs_full["data"]["recommendations"]
            ],
        },
    }

    with respx.mock(base_url="https://prts.maa.plus") as router:
        router.get("/copilot/recommendations").mock(
            return_value=httpx.Response(
                200,
                json=recs_full,
                headers={"Cache-Control": "no-store"},
            )
        )
        svc = _make_service(test_db, maacp_paths, ref_store)
        try:
            # V9: filter by category + box_ref gap
            res = await svc.prts_recommendations(
                category="主题曲",
                box_ref=sample_box_ref,
                limit=10,
            )
            assert res["ok"] is True
            assert res["filters_applied"] == ["category"]
            assert len(res["items"]) == 1
            assert res["items"][0]["operator"]["name"] == "羽毛笔"
            assert res["items"][0]["box"]["owned"] is True
            assert res["items"][0]["box"]["gap"] == {"elite": 0, "level": 0}
            assert res["source"]["cached"] is False

            # Second call hits local 1h cache despite upstream Cache-Control: no-store
            res_cached = await svc.prts_recommendations(role="Caster", rarity=6)
            assert res_cached["source"]["cached"] is True
            assert len(res_cached["items"]) == 1
            assert res_cached["items"][0]["operator"]["name"] == "圣聆初雪"
        finally:
            await svc.aclose()

    # Fallback: dataset without sources -> emits FILTER_UNSUPPORTED warning and ignores stage filter
    with respx.mock(base_url="https://prts.maa.plus") as router:
        router.get("/copilot/recommendations").mock(
            return_value=httpx.Response(200, json=recs_no_sources)
        )
        client = PrtsClient(rate_limiter=_fast_bucket())
        svc_nocache = PrtsService(client)
        try:
            res_fb = await svc_nocache.prts_recommendations(stage="main_01-07", category="主题曲")
            assert res_fb["ok"] is True
            assert len(res_fb["items"]) == 2  # Filters ignored
            warning_codes = [w["code"] for w in res_fb.get("warnings", [])]
            assert warning_codes.count(WarningCode.FILTER_UNSUPPORTED.value) == 2
        finally:
            await svc_nocache.aclose()


@pytest.mark.asyncio
async def test_prts_comments_user_and_levels_p5(
    test_db: Database,
    maacp_paths: Paths,
    ref_store: RefStore,
) -> None:
    comments_json = _load_fixture("comments_query.json")
    user_info_json = _load_fixture("user_info.json")
    user_search_json = _load_fixture("user_search.json")
    levels_json = _load_fixture("levels_v2.json")

    with respx.mock(base_url="https://prts.maa.plus") as router:
        c_route = router.get("/comments/query").mock(
            return_value=httpx.Response(200, json=comments_json)
        )
        ui_route = router.get("/user/info").mock(
            return_value=httpx.Response(200, json=user_info_json)
        )
        us_route = router.get("/user/search").mock(
            return_value=httpx.Response(200, json=user_search_json)
        )
        router.get("/arknights/level/v2").mock(return_value=httpx.Response(200, json=levels_json))

        svc = _make_service(test_db, maacp_paths, ref_store)
        try:
            # P5: comments uses camelCase `copilotId` & `orderBy`, ignores upstream `page=4`
            c_res = await svc.prts_comments("prts://20304", page=1, limit=20, order_by="like")
            c_params = dict(c_route.calls[0].request.url.params)
            assert c_params == {"copilotId": "20304", "page": "1", "limit": "20", "orderBy": "like"}
            assert c_res["page"] == 1
            assert c_res["has_next"] is True
            assert len(c_res["items"]) == 1
            comment = c_res["items"][0]
            assert comment["author_text"]["untrusted"] is True
            assert comment["author_text"]["message"] == "稳过，注意开技能时机"
            # Deleted sub-comment filtered out; live reply kept
            assert len(comment["replies"]) == 1
            assert comment["replies"][0]["comment_id"] == 10014

            # P5: user/info uses `userId`
            u1 = await svc.prts_user(user_id="1")
            assert dict(ui_route.calls[0].request.url.params) == {"userId": "1"}
            assert u1["users"][0]["id"] == "1"
            assert u1["users"][0]["author_text"]["untrusted"] is True

            # P5: user/search uses `userName` and sanitizes handle
            u2 = await svc.prts_user(user_name="MAA")
            assert dict(us_route.calls[0].request.url.params) == {"userName": "MAA"}
            assert u2["users"][0]["user_name"] == "真Dr用MAA"

            # Both or neither user_id/user_name -> SCHEMA_INVALID
            with pytest.raises(MaacpError) as exc_u:
                await svc.prts_user()
            assert exc_u.value.code == ErrorCode.SCHEMA_INVALID

            # prts_stage_resolve & prts_levels alias
            lv_res = await svc.prts_levels("1-7")
            assert lv_res["status"] == "exact"
            assert lv_res["stage"]["stage_id"] == "main_01-07"

            lv_all = await svc.prts_levels(limit=3)
            assert lv_all["ok"] is True
            assert len(lv_all["items"]) == 3
        finally:
            await svc.aclose()


@pytest.mark.asyncio
async def test_prts_service_edge_cases_and_from_settings(
    test_settings: Any,
    test_db: Database,
    maacp_paths: Paths,
    ref_store: RefStore,
    sample_box_ref: str,
) -> None:
    svc_factory = PrtsService.from_settings(test_settings, db=test_db, refs=ref_store)
    assert isinstance(svc_factory, PrtsServiceProtocol)
    await svc_factory.aclose()

    levels_json = _load_fixture("levels_v2.json")
    query_json = _load_fixture("copilot_query_1_7.json")
    many_actions = [{"type": "SpeedUp"} for _ in range(205)]
    big_get = {
        "status_code": 200,
        "data": {
            "id": 30001,
            "uploader": "big_author",
            "uploader_id": "9",
            "content": json.dumps(
                {
                    "version": 3,
                    "stage_name": "main_01-07",
                    "minimum_required": "v9.0.0",
                    "doc": {"title": "超长动作作业", "details": "需要高版本Core"},
                    "opers": [],
                    "groups": [],
                    "actions": many_actions,
                },
                ensure_ascii=False,
            ),
        },
    }

    class ProtocolStyleValidator:
        async def validate(
            self, *, json_data: dict[str, Any], kind: str = "copilot"
        ) -> dict[str, Any]:
            return {
                "valid": True,
                "warnings": [{"code": "CORE_INCOMPATIBLE", "message": "requires v9.0.0"}],
                "reasons": [],
                "cleaned_json": json_data,
            }

    with respx.mock(base_url="https://prts.maa.plus", assert_all_called=False) as router:
        router.get("/arknights/level/v2").mock(return_value=httpx.Response(200, json=levels_json))
        router.get("/copilot/query").mock(return_value=httpx.Response(200, json=query_json))
        router.get("/copilot/get/30001").mock(return_value=httpx.Response(200, json=big_get))

        svc = _make_service(
            test_db,
            maacp_paths,
            ref_store,
            copilot_validator=ProtocolStyleValidator(),
            core_version="v6.23.5",
        )
        try:
            # Search without box_ref (direct pagination path) + keyword only
            s_plain = await svc.prts_search(keyword="羽毛笔", limit=5)
            assert s_plain["ok"] is True
            assert len(s_plain["items"]) >= 1

            # Search with fit_filter="full" filters out one_missing (20305)
            s_full = await svc.prts_search(stage="1-7", box_ref=sample_box_ref, fit_filter="full")
            assert [c["id"] for c in s_full["items"]] == [20304]

            # Validation errors on bad search params
            with pytest.raises(MaacpError) as e_empty:
                await svc.prts_search()
            assert e_empty.value.code == ErrorCode.SCHEMA_INVALID
            with pytest.raises(MaacpError) as e_ord:
                await svc.prts_search(keyword="1-7", order_by="invalid")
            assert e_ord.value.code == ErrorCode.SCHEMA_INVALID
            with pytest.raises(MaacpError) as e_lim:
                await svc.prts_search(keyword="1-7", limit=99)
            assert e_lim.value.code == ErrorCode.SCHEMA_INVALID

            # Get with >200 actions truncates inline actions & marks core_compatible=False
            g_big = await svc.prts_get("prts://30001", include_actions=True)
            assert g_big["ok"] is True
            assert g_big["actions_count"] == 205
            assert "actions" not in g_big
            assert g_big["actions_truncated"] is True
            assert g_big["core_compatible"] is False
            assert g_big["warnings"][0]["code"] == WarningCode.CORE_INCOMPATIBLE.value
        finally:
            await svc.aclose()
