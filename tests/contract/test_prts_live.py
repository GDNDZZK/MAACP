# SPDX-License-Identifier: AGPL-3.0-only
"""Live contract tests against https://prts.maa.plus (skipped by default).

Run explicitly with: ``pytest tests/contract/test_prts_live.py -m live_prts -v``.
Strictly capped at <= 10 real HTTP requests at 1.0 rps.
"""

from __future__ import annotations

import pytest

from maacp.config import PrtsConfig
from maacp.errors import ErrorCode, MaacpError
from maacp.paths import Paths
from maacp.prts.cache import PrtsCache
from maacp.prts.client import PrtsClient
from maacp.prts.service import PrtsService
from maacp.store.db import Database
from maacp.store.refs import RefStore
from maacp.util.ratelimit import AsyncTokenBucket


@pytest.mark.live_prts
@pytest.mark.asyncio
async def test_live_prts_contract_suite(
    test_db: Database,
    maacp_paths: Paths,
    ref_store: RefStore,
) -> None:
    """Verify real prts.maa.plus endpoints, schemas, and P1–P5 in <= 10 requests at 1 rps."""
    cache = PrtsCache(test_db, maacp_paths.prts_cache_dir)
    limiter = AsyncTokenBucket(rate=1.0, capacity=1.0)
    client = PrtsClient(config=PrtsConfig(rps=1.0), cache=cache, rate_limiter=limiter)
    svc = PrtsService(client, refs=ref_store)

    try:
        # Req 1: /arknights/level/v2 (P2)
        lv = await svc.prts_stage_resolve("1-7")
        assert lv["ok"] is True
        assert lv["status"] == "exact"
        assert lv["stage"]["stage_id"] == "main_01-07"

        # Req 2: /copilot/query?level_keyword=main_01-07 (P2 + P3)
        search = await svc.prts_search(stage="1-7", limit=2)
        assert search["ok"] is True
        assert len(search["items"]) >= 1
        first_card = search["items"][0]
        assert first_card["stage"]["stage_id"] == "main_01-07"
        assert first_card["code"].startswith("prts://")
        assert first_card["author_text"]["untrusted"] is True
        first_id = first_card["id"]

        # Req 3: /copilot/get/{id} (P3: full actions present)
        got = await svc.prts_get(f"prts://{first_id}", include_actions=True)
        assert got["ok"] is True
        assert got["id"] == first_id
        assert got["actions_count"] >= 0
        assert got["copilot_ref"] is not None

        # Req 4: P1 HTTP 200 + status_code 404 -> UPSTREAM_NOT_FOUND
        with pytest.raises(MaacpError) as exc_404:
            await svc.prts_get("prts://999999999")
        assert exc_404.value.code == ErrorCode.UPSTREAM_NOT_FOUND

        # Req 5: POST /set/query (P5 + V8: ignores inaccurate response page)
        sets = await svc.prts_set_search(page=1, limit=2)
        assert sets["ok"] is True
        assert sets["page"] == 1
        assert len(sets["items"]) >= 1
        first_set_id = sets["items"][0]["id"]

        # Req 6: GET /set/get (resolve_members=False to keep total requests <= 10)
        set_detail = await svc.prts_set_get(f"prts://s{first_set_id}", resolve_members=False)
        assert set_detail["ok"] is True
        assert set_detail["set"]["id"] == first_set_id
        assert set_detail["set_ref"] is not None

        # Req 7: GET /comments/query (P5: camelCase copilotId + page=1 preserved)
        comments = await svc.prts_comments(first_id, page=1, limit=5)
        assert comments["ok"] is True
        assert comments["page"] == 1

        # Req 8: GET /copilot/recommendations (V9)
        recs = await svc.prts_recommendations(limit=3)
        assert recs["ok"] is True
        assert len(recs["items"]) >= 1
        assert recs["generated_at"]

        # Req 9: GET /user/info (P5: camelCase userId)
        u_info = await svc.prts_user(user_id="1")
        assert u_info["ok"] is True
        assert len(u_info["users"]) == 1
        assert u_info["users"][0]["id"] == "1"

        # Req 10: GET /user/search (P5: camelCase userName)
        u_search = await svc.prts_user(user_name="MAA")
        assert u_search["ok"] is True
        assert len(u_search["users"]) >= 1
    finally:
        await svc.aclose()
