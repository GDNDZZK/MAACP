# SPDX-License-Identifier: AGPL-3.0-only
"""High-level prts.plus service implementing all 8 MCP tools (MCP_SPEC.md §6).

Conforms to :class:`maacp.daemon.services.PrtsServiceProtocol` (methods ``search``,
``get``, ``set_search``, ``set_get``, ``recommendations``, ``comments``,
``stage_resolve``, ``user``, ``aclose``) and also exposes ``prts_*`` aliases
including ``prts_levels``.
"""

from __future__ import annotations

import inspect
import re
from collections.abc import Awaitable, Callable, Mapping
from typing import Any

from maacp.config import Settings
from maacp.errors import ErrorCode, MaacpError, WarningCode, WarningDict, make_warning
from maacp.prts.cache import PrtsCache
from maacp.prts.client import PrtsClient, PrtsResponse
from maacp.prts.codes import format_copilot_codes, format_set_codes, parse_code
from maacp.prts.endpoints import COPYRIGHT_NOTICE, DEFAULT_SITE_BASE
from maacp.prts.levels import LevelIndex, normalize_query_text
from maacp.prts.matching import (
    BoxOperator,
    compute_recommendation_box_gap,
    rank_copilot_cards,
    resolve_box_snapshot,
    score_copilot_fit,
)
from maacp.prts.models import (
    CopilotContent,
    LevelsPayload,
    PaginatedData,
    RawCommentItem,
    RawCopilotItem,
    RawRecommendationsPayload,
    RawSetItem,
    RawUserInfo,
    parse_copilot_content,
)
from maacp.prts.sanitize import (
    build_attribution,
    sanitize_username,
    wrap_comment_author_text,
    wrap_copilot_author_text,
    wrap_set_author_text,
    wrap_user_author_text,
)
from maacp.store.db import Database
from maacp.store.refs import RefStore

CopilotValidatorFn = Callable[[dict[str, Any]], Awaitable[dict[str, Any]] | dict[str, Any]]

MAX_SEARCH_LIMIT: int = 10
MAX_SCAN_LIMIT: int = 150
SCAN_PAGE_SIZE: int = 50
SET_MEMBER_BATCH_SIZE: int = 50
MAX_MATERIALIZE_COUNT: int = 30
MAX_INLINE_ACTIONS: int = 200

_SEMVER_RE = re.compile(r"v?(\d+)(?:\.(\d+))?(?:\.(\d+))?")


def _parse_semver(version: str | None) -> tuple[int, int, int] | None:
    if not version:
        return None
    m = _SEMVER_RE.search(version.strip())
    if not m:
        return None
    major = int(m.group(1))
    minor = int(m.group(2) or 0)
    patch = int(m.group(3) or 0)
    return (major, minor, patch)


def is_core_compatible(minimum_required: str | None, core_version: str | None) -> bool:
    """Return ``True`` unless both versions parse and ``core_version < minimum_required``."""
    req = _parse_semver(minimum_required)
    cur = _parse_semver(core_version)
    if req is None or cur is None:
        return True
    return cur >= req


class PrtsService:
    """Read-only prts.plus service layer backing all 8 ``prts_*`` MCP tools."""

    def __init__(
        self,
        client: PrtsClient,
        *,
        refs: RefStore | None = None,
        copilot_validator: Any | None = None,
        core_version_provider: Callable[[], str | None] | None = None,
        device_uuid_resolver: Callable[[str], str | None] | None = None,
        site_base: str | None = None,
    ) -> None:
        self._client: PrtsClient = client
        self._refs: RefStore | None = refs
        self._copilot_validator: Any | None = copilot_validator
        self._core_version_provider: Callable[[], str | None] | None = core_version_provider
        self._device_uuid_resolver: Callable[[str], str | None] | None = device_uuid_resolver
        self._site_base: str = (site_base or client.site_base or DEFAULT_SITE_BASE).rstrip("/")

        # Cached parsed LevelIndex paired with upstream levels version string
        self._level_index: LevelIndex | None = None
        self._level_index_version: str | None = None

    @classmethod
    def from_settings(
        cls,
        settings: Settings,
        *,
        db: Database,
        refs: RefStore | None = None,
        copilot_validator: Any | None = None,
        core_version_provider: Callable[[], str | None] | None = None,
        device_uuid_resolver: Callable[[str], str | None] | None = None,
    ) -> PrtsService:
        """Factory wiring ``PrtsCache`` and ``PrtsClient`` from ``Settings`` + ``Database``."""
        cache = PrtsCache(db, settings.paths.prts_cache_dir)
        client = PrtsClient(config=settings.prts, cache=cache)
        return cls(
            client,
            refs=refs,
            copilot_validator=copilot_validator,
            core_version_provider=core_version_provider,
            device_uuid_resolver=device_uuid_resolver,
            site_base=settings.prts.site_base,
        )

    @property
    def client(self) -> PrtsClient:
        return self._client

    @property
    def site_base(self) -> str:
        return self._site_base

    async def aclose(self) -> None:
        """Close the underlying HTTP client."""
        await self._client.aclose()

    # ---- Shared helpers ----

    def _source_meta(self, resp: PrtsResponse) -> dict[str, Any]:
        return {
            "site": self._site_base,
            "api": self._client.api_base,
            "fetched_at": resp.fetched_at,
            "cached": resp.cached,
        }

    def _installed_core_version(self) -> str | None:
        if self._core_version_provider is None:
            return None
        return self._core_version_provider()

    async def _load_level_index(self) -> tuple[LevelIndex, PrtsResponse]:
        resp = await self._client.get_levels()
        payload = LevelsPayload.model_validate(resp.data if isinstance(resp.data, dict) else {})
        if self._level_index is None or (
            payload.version and payload.version != self._level_index_version
        ) or len(self._level_index) != len(payload.levels):
            self._level_index = LevelIndex(payload.levels, version=payload.version)
            self._level_index_version = payload.version
        return self._level_index, resp

    def _build_copilot_card(
        self,
        raw: RawCopilotItem,
        content: CopilotContent,
        *,
        level_index: LevelIndex | None = None,
        box_map: Mapping[str, BoxOperator] | None = None,
    ) -> dict[str, Any]:
        code, legacy_code, url = format_copilot_codes(raw.id, site_base=self._site_base)
        attribution = build_attribution(
            raw.uploader,
            raw.uploader_id,
            url=url,
            role="uploader",
        )
        author_text = wrap_copilot_author_text(content.doc.title, content.doc.details)

        stage_id = content.stage_name
        level_entry = (
            level_index.lookup_by_stage_id(stage_id) if (level_index and stage_id) else None
        )
        stage_info = (
            level_entry.to_brief_stage_dict()
            if level_entry is not None
            else {"stage_id": stage_id, "code": "", "name": ""}
        )

        core_compat = is_core_compatible(content.minimum_required, self._installed_core_version())

        opers_summary: list[dict[str, Any]] = []
        for op in content.opers:
            op_dict: dict[str, Any] = {"name": op.name}
            if op.skill is not None:
                op_dict["skill"] = op.skill
            if op.requirements is not None:
                compact_req = op.requirements.to_compact_dict()
                if compact_req:
                    op_dict["requirements"] = compact_req
            opers_summary.append(op_dict)

        groups_summary: list[dict[str, Any]] = [
            {"name": grp.name, "opers": [member.name for member in grp.opers if member.name]}
            for grp in content.groups
        ]

        card: dict[str, Any] = {
            "id": raw.id,
            "code": code,
            "legacy_code": legacy_code,
            "url": url,
            "attribution": attribution,
            "author_text": author_text,
            "stage": stage_info,
            "difficulty": content.difficulty,
            "minimum_required": content.minimum_required,
            "core_compatible": core_compat,
            "opers": opers_summary,
            "groups": groups_summary,
            "stats": {
                "views": raw.views,
                "hot_score": raw.hot_score,
                "rating_level": raw.rating_level,
                "rating_ratio": raw.rating_ratio,
                "not_enough_rating": raw.not_enough_rating,
                "like": raw.like,
                "dislike": raw.dislike,
                "comments_count": raw.comments_count,
            },
            "upload_time": raw.upload_time,
            "available": raw.available,
        }
        if box_map is not None:
            card["fit"] = score_copilot_fit(content, box_map)
        return card

    async def _run_copilot_validator(
        self,
        raw_content_dict: dict[str, Any],
        content: CopilotContent,
    ) -> tuple[dict[str, Any], dict[str, Any]]:
        """Run injected ``copilot_validator`` (W7) or lightweight built-in checks.

        Returns:
            ``(validation_result_dict, payload_to_store)``
        """
        if self._copilot_validator is not None:
            if hasattr(self._copilot_validator, "validate") and callable(
                self._copilot_validator.validate
            ):
                res = self._copilot_validator.validate(json_data=raw_content_dict, kind="copilot")
            elif callable(self._copilot_validator):
                res = self._copilot_validator(raw_content_dict)
            else:
                raise MaacpError(
                    ErrorCode.INTERNAL,
                    "Configured copilot_validator is neither callable nor CopilotServiceProtocol",
                )
            if inspect.isawaitable(res):
                res = await res
            result_dict: dict[str, Any] = (
                dict(res) if isinstance(res, Mapping) else {"valid": bool(res)}
            )
            payload = (
                result_dict.get("copilot")
                or result_dict.get("cleaned_json")
                or result_dict.get("data")
                or raw_content_dict
            )
            raw_warnings = result_dict.get("warnings")
            raw_reasons = result_dict.get("reasons")
            validation = {
                "valid": bool(result_dict.get("valid", False)),
                "migrated_from": result_dict.get("migrated_from"),
                "warnings": list(raw_warnings) if isinstance(raw_warnings, list) else [],
                "reasons": list(raw_reasons) if isinstance(raw_reasons, list) else [],
                "_copilot_ref": result_dict.get("copilot_ref"),
            }
            return validation, dict(payload) if isinstance(payload, Mapping) else raw_content_dict

        # Built-in fallback check when no external W7 validator is injected
        reasons: list[str] = []
        warnings: list[WarningDict] = []
        if not content.stage_name:
            reasons.append("missing stage_name")
        if content.actions is None:
            reasons.append("missing actions array")
        if not is_core_compatible(content.minimum_required, self._installed_core_version()):
            warnings.append(
                make_warning(
                    WarningCode.CORE_INCOMPATIBLE,
                    f"Copilot requires Core >= {content.minimum_required}, "
                    f"installed is {self._installed_core_version()}",
                )
            )
        validation = {
            "valid": len(reasons) == 0,
            "migrated_from": None,
            "warnings": warnings,
            "reasons": reasons,
            "_copilot_ref": None,
        }
        return validation, raw_content_dict

    # ---- Tool 1: prts_search ----

    async def search(
        self,
        *,
        stage: str | None = None,
        difficulty: str | None = None,
        keyword: str | None = None,
        operators: list[str] | None = None,
        exclude_operators: list[str] | None = None,
        uploader_id: str | None = None,
        order_by: str = "hot",
        page: int = 1,
        limit: int = 10,
        box_ref: str | Mapping[str, Any] | None = None,
        fit_filter: str = "any",
        scan_limit: int = 50,
    ) -> dict[str, Any]:
        """Search prts.plus copilots with P2 stage normalization, P3 decoding, and Box scoring."""
        if not any([stage, keyword, operators, exclude_operators, uploader_id]):
            raise MaacpError(
                ErrorCode.SCHEMA_INVALID,
                "At least one of stage, keyword, operators, or uploader_id must be provided",
                details={"required_any_of": ["stage", "keyword", "operators", "uploader_id"]},
            )
        if order_by not in {"hot", "id", "views"}:
            raise MaacpError(
                ErrorCode.SCHEMA_INVALID,
                f"Invalid order_by {order_by!r}; expected 'hot', 'id', or 'views'",
                details={"order_by": order_by},
            )
        if fit_filter not in {"any", "full", "full_or_one_missing"}:
            raise MaacpError(
                ErrorCode.SCHEMA_INVALID,
                f"Invalid fit_filter {fit_filter!r}; "
                "expected 'any', 'full', or 'full_or_one_missing'",
                details={"fit_filter": fit_filter},
            )
        if page < 1:
            raise MaacpError(
                ErrorCode.SCHEMA_INVALID,
                f"page must be >= 1, got {page}",
                details={"page": page},
            )
        if not (1 <= limit <= MAX_SEARCH_LIMIT):
            raise MaacpError(
                ErrorCode.SCHEMA_INVALID,
                f"limit must be between 1 and {MAX_SEARCH_LIMIT}, got {limit}",
                details={"limit": limit, "max": MAX_SEARCH_LIMIT},
            )
        if not (1 <= scan_limit <= MAX_SCAN_LIMIT):
            raise MaacpError(
                ErrorCode.SCHEMA_INVALID,
                f"scan_limit must be between 1 and {MAX_SCAN_LIMIT}, got {scan_limit}",
                details={"scan_limit": scan_limit, "max": MAX_SCAN_LIMIT},
            )

        resolved_box_ref, box_map = resolve_box_snapshot(
            box_ref,
            refs=self._refs,
            device_uuid_resolver=self._device_uuid_resolver,
        )

        # P2: Normalize stage first; do NOT query upstream if ambiguous or not_found
        level_index: LevelIndex | None = None
        normalization: dict[str, Any] | None = None
        normalized_stage: dict[str, Any] | None = None
        canonical_stage_id: str | None = None

        if stage is not None:
            level_index, levels_resp = await self._load_level_index()
            normalization = level_index.resolve(stage, difficulty=difficulty)
            if normalization["status"] in {"ambiguous", "not_found"}:
                return {
                    "ok": True,
                    "normalization": normalization,
                    "stage": None,
                    "total": 0,
                    "has_next": False,
                    "page": page,
                    "items": [],
                    "dropped_mismatch": 0,
                    "content_invalid_count": 0,
                    "box_ref": resolved_box_ref,
                    "source": self._source_meta(levels_resp),
                    "notice": COPYRIGHT_NOTICE,
                }
            normalized_stage = normalization["stage"]
            if isinstance(normalized_stage, dict):
                canonical_stage_id = str(normalized_stage.get("stage_id") or "") or None
        # Build operator query string (`~` prefix for exclusions)
        op_tokens: list[str] = []
        if operators:
            op_tokens.extend(op.strip() for op in operators if op.strip())
        if exclude_operators:
            for ex in exclude_operators:
                cleaned = ex.strip()
                if cleaned:
                    op_tokens.append(cleaned if cleaned.startswith("~") else f"~{cleaned}")
        operator_param = ",".join(op_tokens) if op_tokens else None

        raw_records: list[dict[str, Any]] = []
        upstream_total = 0
        upstream_has_next = False
        last_resp: PrtsResponse

        if box_map is not None:
            # Box-matching scan mode (MCP_SPEC §6.6): pull up to scan_limit in pages of 50
            fetched = 0
            scan_page = 1
            last_resp = PrtsResponse(data={}, fetched_at="", cached=False)
            while fetched < scan_limit:
                batch_size = min(SCAN_PAGE_SIZE, scan_limit - fetched)
                resp = await self._client.query_copilots(
                    level_keyword=canonical_stage_id,
                    document=keyword,
                    operator=operator_param,
                    uploader_id=uploader_id,
                    order_by=order_by,
                    desc=True,
                    page=scan_page,
                    limit=batch_size,
                )
                last_resp = resp
                paged = PaginatedData.model_validate(
                    resp.data if isinstance(resp.data, dict) else {}
                )
                upstream_total = paged.total
                upstream_has_next = paged.has_next
                if not paged.data:
                    break
                raw_records.extend(paged.data)
                fetched += len(paged.data)
                if not paged.has_next:
                    break
                scan_page += 1
        else:
            last_resp = await self._client.query_copilots(
                level_keyword=canonical_stage_id,
                document=keyword,
                operator=operator_param,
                uploader_id=uploader_id,
                order_by=order_by,
                desc=True,
                page=page,
                limit=limit,
            )
            paged = PaginatedData.model_validate(
                last_resp.data if isinstance(last_resp.data, dict) else {}
            )
            upstream_total = paged.total
            upstream_has_next = paged.has_next
            raw_records = paged.data

        # Parse content (P3), verify stage_name (P2), build cards & score Box fit
        cards: list[dict[str, Any]] = []
        dropped_mismatch = 0
        content_invalid_count = 0

        for record in raw_records:
            raw_item = RawCopilotItem.model_validate(record)
            _, content, is_invalid = parse_copilot_content(raw_item.content)
            if is_invalid or content is None:
                content_invalid_count += 1
                continue

            # P2: Secondary stage_name verification to discard mismatched upstream results
            if canonical_stage_id is not None and content.stage_name != canonical_stage_id:
                dropped_mismatch += 1
                continue

            cards.append(
                self._build_copilot_card(
                    raw_item,
                    content,
                    level_index=level_index,
                    box_map=box_map,
                )
            )

        if box_map is not None:
            if fit_filter == "full":
                cards = [c for c in cards if (c.get("fit") or {}).get("level") == "full"]
            elif fit_filter == "full_or_one_missing":
                cards = [
                    c
                    for c in cards
                    if (c.get("fit") or {}).get("level") in {"full", "one_missing"}
                ]
            cards = rank_copilot_cards(cards)
            start = (page - 1) * limit
            end = start + limit
            has_next = end < len(cards) or upstream_has_next
            items = cards[start:end]
        else:
            items = cards[:limit]
            has_next = upstream_has_next

        return {
            "ok": True,
            "normalization": normalization,
            "stage": normalized_stage,
            "total": upstream_total,
            "has_next": has_next,
            "page": page,
            "items": items,
            "dropped_mismatch": dropped_mismatch,
            "content_invalid_count": content_invalid_count,
            "box_ref": resolved_box_ref,
            "source": self._source_meta(last_resp),
            "notice": COPYRIGHT_NOTICE,
        }

    # ---- Tool 2: prts_get ----

    async def get(
        self,
        code: str | int,
        *,
        include_actions: bool = False,
        box_ref: str | Mapping[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Fetch full copilot by code/URL/ID, validate, persist to ``RefStore``, and return card."""
        parsed = parse_code(code, expected_kind="copilot", site_base=self._site_base)
        resolved_box_ref, box_map = resolve_box_snapshot(
            box_ref,
            refs=self._refs,
            device_uuid_resolver=self._device_uuid_resolver,
        )

        resp = await self._client.get_copilot(parsed.id)
        raw_item = RawCopilotItem.model_validate(resp.data if isinstance(resp.data, dict) else {})
        raw_content_dict, content, is_invalid = parse_copilot_content(raw_item.content)

        if is_invalid or content is None or raw_content_dict is None:
            code_str, legacy_code, url = format_copilot_codes(
                raw_item.id, site_base=self._site_base
            )
            return {
                "ok": True,
                "id": raw_item.id,
                "code": code_str,
                "legacy_code": legacy_code,
                "url": url,
                "attribution": build_attribution(
                    raw_item.uploader, raw_item.uploader_id, url=url, role="uploader"
                ),
                "author_text": wrap_copilot_author_text("", ""),
                "stage": {"stage_id": "", "code": "", "name": ""},
                "content_invalid": True,
                "actions_count": 0,
                "validation": {
                    "valid": False,
                    "migrated_from": None,
                    "warnings": [],
                    "reasons": ["content_invalid: failed to decode copilot content JSON"],
                },
                "copilot_ref": None,
                "box_ref": resolved_box_ref,
                "source": self._source_meta(resp),
                "notice": COPYRIGHT_NOTICE,
            }

        card = self._build_copilot_card(
            raw_item,
            content,
            level_index=self._level_index,
            box_map=box_map,
        )

        validation_raw, payload_to_store = await self._run_copilot_validator(
            raw_content_dict,
            content,
        )
        validator_ref = validation_raw.pop("_copilot_ref", None)

        copilot_ref: str | None = None
        if validation_raw["valid"]:
            if isinstance(validator_ref, str) and validator_ref:
                copilot_ref = validator_ref
            elif self._refs is not None:
                record = self._refs.put_prts_copilot(
                    raw_item.id,
                    payload_to_store,
                    meta={
                        "prts_id": raw_item.id,
                        "code": card["code"],
                        "legacy_code": card["legacy_code"],
                        "url": card["url"],
                        "attribution": card["attribution"],
                        "stage_name": content.stage_name,
                        "minimum_required": content.minimum_required,
                    },
                )
                copilot_ref = record.ref

        actions_list = content.actions if content.actions is not None else []
        actions_count = len(actions_list)

        result: dict[str, Any] = {
            "ok": True,
            **card,
            "content_invalid": False,
            "actions_count": actions_count,
            "validation": validation_raw,
            "copilot_ref": copilot_ref,
            "box_ref": resolved_box_ref,
            "source": self._source_meta(resp),
            "notice": COPYRIGHT_NOTICE,
        }
        if include_actions:
            if actions_count <= MAX_INLINE_ACTIONS:
                result["actions"] = actions_list
            else:
                result["actions_truncated"] = True
        if validation_raw["warnings"]:
            result["warnings"] = validation_raw["warnings"]
        return result

    # ---- Tool 3: prts_set_search ----

    async def set_search(
        self,
        *,
        keyword: str | None = None,
        creator_id: str | None = None,
        order_by: str = "hot",
        page: int = 1,
        limit: int = 10,
    ) -> dict[str, Any]:
        """Search operation sets via ``POST /set/query`` (P5: ignores response ``page``)."""
        if order_by not in {"hot", "id"}:
            raise MaacpError(
                ErrorCode.SCHEMA_INVALID,
                f"Invalid order_by {order_by!r}; expected 'hot' or 'id'",
                details={"order_by": order_by},
            )
        if page < 1:
            raise MaacpError(
                ErrorCode.SCHEMA_INVALID,
                f"page must be >= 1, got {page}",
                details={"page": page},
            )
        if not (1 <= limit <= 50):
            raise MaacpError(
                ErrorCode.SCHEMA_INVALID,
                f"limit must be between 1 and 50, got {limit}",
                details={"limit": limit},
            )

        resp = await self._client.query_sets(
            page=page,
            limit=limit,
            keyword=keyword,
            creator_id=creator_id,
            order_by=order_by,
        )
        paged = PaginatedData.model_validate(resp.data if isinstance(resp.data, dict) else {})

        items: list[dict[str, Any]] = []
        for entry in paged.data:
            raw_set = RawSetItem.model_validate(entry)
            items.append(self._build_set_summary(raw_set))

        return {
            "ok": True,
            "total": paged.total,
            "has_next": paged.has_next,
            # P5: Always echo requested `page`, NEVER upstream's inaccurate `paged.page`
            "page": page,
            "items": items,
            "source": self._source_meta(resp),
            "notice": COPYRIGHT_NOTICE,
        }

    def _build_set_summary(self, raw_set: RawSetItem) -> dict[str, Any]:
        code, legacy_code, url = format_set_codes(raw_set.id, site_base=self._site_base)
        return {
            "id": raw_set.id,
            "code": code,
            "legacy_code": legacy_code,
            "url": url,
            "attribution": build_attribution(
                raw_set.creator,
                raw_set.creator_id,
                url=url,
                role="creator",
            ),
            "author_text": wrap_set_author_text(raw_set.name, raw_set.description),
            "copilot_ids": list(raw_set.copilot_ids),
            "copilot_count": len(raw_set.copilot_ids),
            "create_time": raw_set.create_time,
            "update_time": raw_set.update_time,
            "status": raw_set.status,
        }

    # ---- Tool 4: prts_set_get ----

    async def set_get(
        self,
        code: str | int,
        *,
        resolve_members: bool = True,
        materialize: bool = False,
        box_ref: str | Mapping[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Fetch an operation set, optionally batch-resolving members and materializing refs."""
        parsed = parse_code(code, expected_kind="set", site_base=self._site_base)
        resolved_box_ref, box_map = resolve_box_snapshot(
            box_ref,
            refs=self._refs,
            device_uuid_resolver=self._device_uuid_resolver,
        )

        resp = await self._client.get_set(parsed.id)
        raw_set = RawSetItem.model_validate(resp.data if isinstance(resp.data, dict) else {})
        set_summary = self._build_set_summary(raw_set)
        member_ids = list(raw_set.copilot_ids)

        members: list[dict[str, Any]] = []
        missing_ids: list[int] = []
        warnings: list[WarningDict] = []

        if resolve_members and member_ids:
            found_by_id: dict[int, dict[str, Any]] = {}
            for offset in range(0, len(member_ids), SET_MEMBER_BATCH_SIZE):
                chunk = member_ids[offset : offset + SET_MEMBER_BATCH_SIZE]
                batch_resp = await self._client.query_copilots(
                    copilot_ids=chunk,
                    page=1,
                    limit=len(chunk),
                )
                paged = PaginatedData.model_validate(
                    batch_resp.data if isinstance(batch_resp.data, dict) else {}
                )
                for record in paged.data:
                    raw_item = RawCopilotItem.model_validate(record)
                    _, content, is_invalid = parse_copilot_content(raw_item.content)
                    if is_invalid or content is None:
                        continue
                    found_by_id[raw_item.id] = self._build_copilot_card(
                        raw_item,
                        content,
                        level_index=self._level_index,
                        box_map=box_map,
                    )
            for cid in member_ids:
                if cid in found_by_id:
                    members.append(found_by_id[cid])
                else:
                    missing_ids.append(cid)

        copilot_refs: list[dict[str, Any]] | None = None
        if materialize:
            copilot_refs = []
            target_ids = member_ids[:MAX_MATERIALIZE_COUNT]
            if len(member_ids) > MAX_MATERIALIZE_COUNT:
                warnings.append(
                    make_warning(
                        WarningCode.FIELD_DROPPED,
                        f"Set has {len(member_ids)} members; materialized first "
                        f"{MAX_MATERIALIZE_COUNT} only.",
                    )
                )
            for cid in target_ids:
                try:
                    item_res = await self.get(
                        f"prts://{cid}",
                        include_actions=False,
                        box_ref=box_ref,
                    )
                except MaacpError as exc:
                    if exc.code == ErrorCode.UPSTREAM_NOT_FOUND:
                        if cid not in missing_ids:
                            missing_ids.append(cid)
                        copilot_refs.append(
                            {
                                "id": cid,
                                "copilot_ref": None,
                                "valid": False,
                                "error": exc.code.value,
                            }
                        )
                        continue
                    raise
                copilot_refs.append(
                    {
                        "id": cid,
                        "copilot_ref": item_res.get("copilot_ref"),
                        "valid": bool((item_res.get("validation") or {}).get("valid", False)),
                    }
                )

        set_ref: str | None = None
        if self._refs is not None:
            set_blob = {
                "set": set_summary,
                "members": members,
                "missing_ids": missing_ids,
                "copilot_refs": copilot_refs,
            }
            ref_record = self._refs.put(
                "set",
                set_blob,
                meta={
                    "prts_set_id": raw_set.id,
                    "code": set_summary["code"],
                    "url": set_summary["url"],
                    "copilot_count": len(member_ids),
                },
            )
            set_ref = ref_record.ref

        result: dict[str, Any] = {
            "ok": True,
            "set": set_summary,
            "members": members,
            "missing_ids": missing_ids,
            "set_ref": set_ref,
            "box_ref": resolved_box_ref,
            "source": self._source_meta(resp),
            "notice": COPYRIGHT_NOTICE,
        }
        if copilot_refs is not None:
            result["copilot_refs"] = copilot_refs
        if warnings:
            result["warnings"] = warnings
        return result

    # ---- Tool 5: prts_recommendations ----

    async def recommendations(
        self,
        *,
        operator: str | None = None,
        role: str | None = None,
        rarity: int | None = None,
        category: str | None = None,
        activity: str | None = None,
        stage: str | None = None,
        box_ref: str | Mapping[str, Any] | None = None,
        limit: int = 10,
    ) -> dict[str, Any]:
        """Fetch operator recommendations (cached 1h locally) and filter locally (V9)."""
        if not (1 <= limit <= 100):
            raise MaacpError(
                ErrorCode.SCHEMA_INVALID,
                f"limit must be between 1 and 100, got {limit}",
                details={"limit": limit},
            )

        resolved_box_ref, box_map = resolve_box_snapshot(
            box_ref,
            refs=self._refs,
            device_uuid_resolver=self._device_uuid_resolver,
        )

        resp = await self._client.get_recommendations()
        payload = RawRecommendationsPayload.model_validate(
            resp.data if isinstance(resp.data, dict) else {}
        )

        stage_map = {s.id.lower(): s for s in payload.stages if s.id}
        has_sources = any(isinstance(item.sources, list) for item in payload.recommendations)

        warnings: list[WarningDict] = []
        filters_applied: list[str] = []

        # V9: Check whether stage/category/activity filters are supported by this dataset
        use_stage_filter = False
        use_category_filter = False
        use_activity_filter = False

        if stage:
            if has_sources:
                use_stage_filter = True
                filters_applied.append("stage")
            else:
                warnings.append(
                    make_warning(
                        WarningCode.FILTER_UNSUPPORTED,
                        "Recommendations dataset lacks per-item stage sources; "
                        "'stage' filter ignored.",
                    )
                )
        if category:
            if has_sources and stage_map:
                use_category_filter = True
                filters_applied.append("category")
            else:
                warnings.append(
                    make_warning(
                        WarningCode.FILTER_UNSUPPORTED,
                        "Recommendations dataset lacks stage category links; "
                        "'category' filter ignored.",
                    )
                )
        if activity:
            if has_sources and stage_map:
                use_activity_filter = True
                filters_applied.append("activity")
            else:
                warnings.append(
                    make_warning(
                        WarningCode.FILTER_UNSUPPORTED,
                        "Recommendations dataset lacks stage activity links; "
                        "'activity' filter ignored.",
                    )
                )

        if operator:
            filters_applied.append("operator")
        if role:
            filters_applied.append("role")
        if rarity is not None:
            filters_applied.append("rarity")

        op_q = normalize_query_text(operator).lower() if operator else ""
        role_q = normalize_query_text(role).lower() if role else ""
        stage_q = normalize_query_text(stage).lower() if stage else ""
        cat_q = normalize_query_text(category).lower() if category else ""
        act_q = normalize_query_text(activity).lower() if activity else ""

        matched: list[dict[str, Any]] = []
        for item in payload.recommendations:
            op_info = item.operator
            op_name = str(op_info.get("name") or "")
            op_id = str(op_info.get("id") or "")
            op_role = str(op_info.get("role") or "")
            op_rarity = op_info.get("rarity")

            if op_q and op_q not in op_name.lower() and op_q not in op_id.lower():
                continue
            if role_q and op_role.lower() != role_q:
                continue
            if rarity is not None and op_rarity != rarity:
                continue

            if use_stage_filter or use_category_filter or use_activity_filter:
                sources = item.sources or []
                if not self._matches_source_filters(
                    sources,
                    stage_map,
                    stage_q=stage_q if use_stage_filter else "",
                    cat_q=cat_q if use_category_filter else "",
                    act_q=act_q if use_activity_filter else "",
                ):
                    continue

            out_entry: dict[str, Any] = {
                "operator": {
                    "id": op_id,
                    "name": op_name,
                    "role": op_role,
                    "rarity": op_rarity,
                    "modules": list(op_info.get("modules") or []),
                },
                "score": item.score,
                "stage_count": item.stage_count,
                "family_count": item.family_count,
                "recent_stage_count": item.recent_stage_count,
                "recent_family_count": item.recent_family_count,
                "status": item.status,
                "branches": item.branches,
            }
            if box_map is not None:
                out_entry["box"] = compute_recommendation_box_gap(op_name, item.branches, box_map)
            matched.append(out_entry)

        result: dict[str, Any] = {
            "ok": True,
            "generated_at": payload.generated_at,
            "algorithm_version": payload.algorithm_version,
            "total_matched": len(matched),
            "items": matched[:limit],
            "filters_applied": filters_applied,
            "box_ref": resolved_box_ref,
            "source": self._source_meta(resp),
            "notice": COPYRIGHT_NOTICE,
        }
        if warnings:
            result["warnings"] = warnings
        return result

    @staticmethod
    def _matches_source_filters(
        sources: list[dict[str, Any]],
        stage_map: Mapping[str, Any],
        *,
        stage_q: str,
        cat_q: str,
        act_q: str,
    ) -> bool:
        for src in sources:
            sid = str(src.get("stage_id") or "").lower()
            meta = stage_map.get(sid)
            meta_name = str(meta.name).lower() if meta is not None else ""
            meta_cat = str(meta.category).lower() if meta is not None else ""
            meta_act = str(meta.activity).lower() if meta is not None else ""

            if stage_q and (stage_q not in sid and stage_q not in meta_name):
                continue
            if cat_q and cat_q not in meta_cat:
                continue
            if act_q and act_q not in meta_act:
                continue
            return True
        return False

    # ---- Tool 6: prts_comments ----

    async def comments(
        self,
        copilot_id: int | str,
        *,
        page: int = 1,
        limit: int = 20,
        order_by: str | None = None,
    ) -> dict[str, Any]:
        """Fetch sanitized comments for a copilot (P5: camelCase params, ignore response page)."""
        parsed = parse_code(copilot_id, expected_kind="copilot", site_base=self._site_base)
        if page < 1:
            raise MaacpError(
                ErrorCode.SCHEMA_INVALID,
                f"page must be >= 1, got {page}",
                details={"page": page},
            )
        if not (1 <= limit <= 50):
            raise MaacpError(
                ErrorCode.SCHEMA_INVALID,
                f"limit must be between 1 and 50, got {limit}",
                details={"limit": limit},
            )

        resp = await self._client.query_comments(
            copilot_id=parsed.id,
            page=page,
            limit=limit,
            order_by=order_by,
        )
        paged = PaginatedData.model_validate(resp.data if isinstance(resp.data, dict) else {})

        items: list[dict[str, Any]] = []
        for entry in paged.data:
            raw_c = RawCommentItem.model_validate(entry)
            replies: list[dict[str, Any]] = []
            for sub in raw_c.sub_comments_infos:
                if sub.deleted:
                    continue
                replies.append(
                    {
                        "comment_id": sub.comment_id,
                        "attribution": build_attribution(
                            sub.uploader, sub.uploader_id, role="uploader"
                        ),
                        "author_text": wrap_comment_author_text(sub.message),
                        "upload_time": sub.upload_time,
                        "like": sub.like,
                        "dislike": sub.dislike,
                        "topping": False,
                        "replies": [],
                    }
                )
            items.append(
                {
                    "comment_id": raw_c.comment_id,
                    "attribution": build_attribution(
                        raw_c.uploader, raw_c.uploader_id, role="uploader"
                    ),
                    "author_text": wrap_comment_author_text(raw_c.message),
                    "upload_time": raw_c.upload_time,
                    "like": raw_c.like,
                    "dislike": raw_c.dislike,
                    "topping": raw_c.topping,
                    "replies": replies,
                }
            )

        return {
            "ok": True,
            "copilot_id": parsed.id,
            # P5: Always return requested `page`, NEVER upstream's inaccurate `paged.page`
            "page": page,
            "has_next": paged.has_next,
            "total": paged.total,
            "items": items,
            "source": self._source_meta(resp),
            "notice": COPYRIGHT_NOTICE,
        }

    # ---- Tool 7: prts_stage_resolve / prts_levels ----

    async def stage_resolve(
        self,
        query: str,
        *,
        difficulty: str | None = None,
        limit: int = 10,
    ) -> dict[str, Any]:
        """Resolve a stage query into canonical ``stage_id`` via ``/arknights/level/v2``."""
        level_index, resp = await self._load_level_index()
        resolved = level_index.resolve(query, difficulty=difficulty, limit=limit)
        return {
            "ok": True,
            "query": query,
            "difficulty": difficulty,
            "status": resolved["status"],
            "stage": resolved["stage"],
            "candidates": resolved["candidates"],
            "levels_version": level_index.version,
            "source": self._source_meta(resp),
            "notice": COPYRIGHT_NOTICE,
        }

    async def prts_levels(
        self,
        query: str | None = None,
        *,
        difficulty: str | None = None,
        limit: int = 10,
    ) -> dict[str, Any]:
        """Resolve a stage query or list cached levels when ``query`` is omitted."""
        if query is not None:
            return await self.stage_resolve(query, difficulty=difficulty, limit=limit)
        if limit <= 0:
            raise MaacpError(
                ErrorCode.SCHEMA_INVALID,
                f"limit must be positive, got {limit}",
                details={"limit": limit},
            )
        level_index, resp = await self._load_level_index()
        return {
            "ok": True,
            "levels_version": level_index.version,
            "total": len(level_index),
            "items": [entry.to_stage_dict() for entry in level_index.levels[:limit]],
            "source": self._source_meta(resp),
            "notice": COPYRIGHT_NOTICE,
        }

    # ---- Tool 8: prts_user ----

    async def user(
        self,
        *,
        user_id: str | None = None,
        user_name: str | None = None,
    ) -> dict[str, Any]:
        """Look up prts.plus user by ``userId`` or search by ``userName`` (P5 camelCase)."""
        uid = user_id.strip() if isinstance(user_id, str) else ""
        uname = user_name.strip() if isinstance(user_name, str) else ""

        if bool(uid) == bool(uname):
            raise MaacpError(
                ErrorCode.SCHEMA_INVALID,
                "Provide exactly one of user_id or user_name",
                details={"user_id": user_id, "user_name": user_name},
            )

        if uid:
            resp = await self._client.get_user_info(uid)
            raw_list = [resp.data] if isinstance(resp.data, dict) else []
        else:
            resp = await self._client.search_users(uname)
            raw_list = resp.data if isinstance(resp.data, list) else []

        users: list[dict[str, Any]] = []
        for entry in raw_list:
            if not isinstance(entry, dict):
                continue
            raw_u = RawUserInfo.model_validate(entry)
            safe_name = sanitize_username(raw_u.user_name)
            users.append(
                {
                    "id": str(raw_u.id),
                    "user_name": safe_name,
                    "author_text": wrap_user_author_text(raw_u.user_name),
                    "activated": raw_u.activated,
                    "following_count": raw_u.following_count,
                    "fans_count": raw_u.fans_count,
                }
            )

        return {
            "ok": True,
            "users": users,
            "source": self._source_meta(resp),
            "notice": COPYRIGHT_NOTICE,
        }

    # ---- Convenience prts_* aliases matching MCP tool names ----

    prts_search = search
    prts_get = get
    prts_set_search = set_search
    prts_set_get = set_get
    prts_recommendations = recommendations
    prts_comments = comments
    prts_stage_resolve = stage_resolve
    prts_user = user


__all__ = [
    "MAX_INLINE_ACTIONS",
    "MAX_MATERIALIZE_COUNT",
    "MAX_SCAN_LIMIT",
    "MAX_SEARCH_LIMIT",
    "SCAN_PAGE_SIZE",
    "SET_MEMBER_BATCH_SIZE",
    "CopilotValidatorFn",
    "PrtsService",
    "is_core_compatible",
]
