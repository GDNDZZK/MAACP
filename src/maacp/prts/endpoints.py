# SPDX-License-Identifier: AGPL-3.0-only
"""Frozen prts.plus endpoint definitions and parameter builders (P5).

Enforces exact per-endpoint parameter casing observed against https://prts.maa.plus:
- Copilot & set endpoints use ``snake_case`` (``level_keyword``, ``copilot_ids``,
  ``uploader_id``, ``order_by``, ``creator_id``).
- Comment & user endpoints use ``camelCase`` (``copilotId``, ``orderBy``,
  ``userId``, ``userName``).
- ``GET /comments/query`` and ``POST /set/query`` return an inaccurate ``page``
  field (actually total pages); callers must rely on requested ``page`` and
  response ``has_next``.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Literal

DEFAULT_API_BASE: str = "https://prts.maa.plus"
DEFAULT_SITE_BASE: str = "https://prts.plus"
COPYRIGHT_NOTICE: str = "作业版权归原作者所有，请保留署名与链接"

HttpMethod = Literal["GET", "POST"]
NamingStyle = Literal["snake_case", "camelCase", "none"]
TtlCategory = Literal["query", "get", "set", "levels", "recommendations", "comments", "user"]


@dataclass(frozen=True, slots=True)
class EndpointSpec:
    """Declarative specification for a single prts.plus HTTP endpoint."""

    name: str
    method: HttpMethod
    path: str
    ttl_category: TtlCategory
    naming_style: NamingStyle
    allowed_params: frozenset[str]
    ignore_response_page: bool = False


COPILOT_QUERY = EndpointSpec(
    name="copilot_query",
    method="GET",
    path="/copilot/query",
    ttl_category="query",
    naming_style="snake_case",
    allowed_params=frozenset(
        {
            "level_keyword",
            "document",
            "operator",
            "uploader_id",
            "copilot_ids",
            "order_by",
            "desc",
            "page",
            "limit",
        }
    ),
    ignore_response_page=False,
)

COPILOT_GET = EndpointSpec(
    name="copilot_get",
    method="GET",
    path="/copilot/get/{id}",
    ttl_category="get",
    naming_style="none",
    allowed_params=frozenset(),
    ignore_response_page=False,
)

SET_QUERY = EndpointSpec(
    name="set_query",
    method="POST",
    path="/set/query",
    ttl_category="set",
    naming_style="snake_case",
    allowed_params=frozenset({"page", "limit", "keyword", "creator_id", "order_by"}),
    ignore_response_page=True,  # P5: upstream returns total pages in `page`
)

SET_GET = EndpointSpec(
    name="set_get",
    method="GET",
    path="/set/get",
    ttl_category="set",
    naming_style="snake_case",
    allowed_params=frozenset({"id"}),
    ignore_response_page=False,
)

COPILOT_RECOMMENDATIONS = EndpointSpec(
    name="copilot_recommendations",
    method="GET",
    path="/copilot/recommendations",
    ttl_category="recommendations",
    naming_style="none",
    allowed_params=frozenset(),
    ignore_response_page=False,
)

COMMENTS_QUERY = EndpointSpec(
    name="comments_query",
    method="GET",
    path="/comments/query",
    ttl_category="comments",
    naming_style="camelCase",
    allowed_params=frozenset({"copilotId", "page", "limit", "orderBy"}),
    ignore_response_page=True,  # P5: upstream returns total pages in `page`
)

LEVELS_V2 = EndpointSpec(
    name="levels_v2",
    method="GET",
    path="/arknights/level/v2",
    ttl_category="levels",
    naming_style="none",
    allowed_params=frozenset(),
    ignore_response_page=False,
)

USER_INFO = EndpointSpec(
    name="user_info",
    method="GET",
    path="/user/info",
    ttl_category="user",
    naming_style="camelCase",
    allowed_params=frozenset({"userId"}),
    ignore_response_page=False,
)

USER_SEARCH = EndpointSpec(
    name="user_search",
    method="GET",
    path="/user/search",
    ttl_category="user",
    naming_style="camelCase",
    allowed_params=frozenset({"userName"}),
    ignore_response_page=False,
)

ALL_ENDPOINTS: tuple[EndpointSpec, ...] = (
    COPILOT_QUERY,
    COPILOT_GET,
    SET_QUERY,
    SET_GET,
    COPILOT_RECOMMENDATIONS,
    COMMENTS_QUERY,
    LEVELS_V2,
    USER_INFO,
    USER_SEARCH,
)


def copilot_url(copilot_id: int, *, site_base: str = DEFAULT_SITE_BASE) -> str:
    """Return canonical public web URL for a copilot operation."""
    return f"{site_base.rstrip('/')}/operation/{copilot_id}"


def set_url(set_id: int, *, site_base: str = DEFAULT_SITE_BASE) -> str:
    """Return canonical public web URL for an operation set."""
    return f"{site_base.rstrip('/')}/operation-set/{set_id}"


def build_copilot_query_params(
    *,
    level_keyword: str | None = None,
    document: str | None = None,
    operator: str | None = None,
    uploader_id: str | None = None,
    copilot_ids: list[int] | None = None,
    order_by: str = "hot",
    desc: bool = True,
    page: int = 1,
    limit: int = 10,
) -> dict[str, Any]:
    """Build strictly-named ``snake_case`` query parameters for ``GET /copilot/query``."""
    params: dict[str, Any] = {
        "order_by": order_by,
        "desc": "true" if desc else "false",
        "page": page,
        "limit": limit,
    }
    if level_keyword:
        params["level_keyword"] = level_keyword
    if document:
        params["document"] = document
    if operator:
        params["operator"] = operator
    if uploader_id:
        params["uploader_id"] = str(uploader_id)
    if copilot_ids:
        params["copilot_ids"] = ",".join(str(cid) for cid in copilot_ids)
    return params


def build_set_query_body(
    *,
    page: int = 1,
    limit: int = 10,
    keyword: str | None = None,
    creator_id: str | None = None,
    order_by: str | None = "hot",
) -> dict[str, Any]:
    """Build strictly-named JSON request body for ``POST /set/query`` (V8)."""
    body: dict[str, Any] = {
        "page": page,
        "limit": limit,
    }
    if keyword:
        body["keyword"] = keyword
    if creator_id:
        body["creator_id"] = str(creator_id)
    if order_by:
        body["order_by"] = order_by
    return body


def build_set_get_params(set_id: int) -> dict[str, Any]:
    """Build query parameters for ``GET /set/get``."""
    return {"id": set_id}


def build_comments_query_params(
    *,
    copilot_id: int,
    page: int = 1,
    limit: int = 20,
    order_by: str | None = None,
) -> dict[str, Any]:
    """Build strictly-named ``camelCase`` query parameters for ``GET /comments/query`` (P5)."""
    params: dict[str, Any] = {
        "copilotId": copilot_id,
        "page": page,
        "limit": limit,
    }
    if order_by:
        params["orderBy"] = order_by
    return params


def build_user_info_params(user_id: str) -> dict[str, Any]:
    """Build strictly-named ``camelCase`` query parameters for ``GET /user/info`` (P5)."""
    return {"userId": str(user_id)}


def build_user_search_params(user_name: str) -> dict[str, Any]:
    """Build strictly-named ``camelCase`` query parameters for ``GET /user/search`` (P5)."""
    return {"userName": user_name}


__all__ = [
    "ALL_ENDPOINTS",
    "COMMENTS_QUERY",
    "COPILOT_GET",
    "COPILOT_QUERY",
    "COPILOT_RECOMMENDATIONS",
    "COPYRIGHT_NOTICE",
    "DEFAULT_API_BASE",
    "DEFAULT_SITE_BASE",
    "LEVELS_V2",
    "SET_GET",
    "SET_QUERY",
    "USER_INFO",
    "USER_SEARCH",
    "EndpointSpec",
    "HttpMethod",
    "NamingStyle",
    "TtlCategory",
    "build_comments_query_params",
    "build_copilot_query_params",
    "build_set_get_params",
    "build_set_query_body",
    "build_user_info_params",
    "build_user_search_params",
    "copilot_url",
    "set_url",
]
