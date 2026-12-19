# SPDX-License-Identifier: AGPL-3.0-only
"""prts.plus short code & web URL parser (P4).

Handles:
- Operations (copilots): ``prts://<id>``, ``maa://<id>``, ``<id>``,
  ``https://prts.plus/operation/<id>``
- Operation sets: ``prts://s<id>``, ``maa://s<id>``, ``maa://<id>s``,
  ``s<id>``, ``<id>s``, ``https://prts.plus/operation-set/<id>``

Always formats canonical outputs using the post-2026-07-20 ``prts://`` scheme
alongside ``legacy_code`` (``maa://``).
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Literal

from maacp.errors import ErrorCode, MaacpError
from maacp.prts.endpoints import DEFAULT_SITE_BASE, copilot_url, set_url

CodeKind = Literal["copilot", "set"]

# MCP_SPEC §6.4 regex (case-insensitive for scheme and `s` marker)
_SHORT_CODE_RE = re.compile(
    r"^(?:(?P<scheme>prts|maa)://)?(?P<prefix_s>s)?(?P<digits>\d{1,10})(?P<suffix_s>s)?$",
    re.IGNORECASE,
)

_COPILOT_URL_RE = re.compile(
    r"^https?://(?:www\.)?prts\.plus/(?:operation|id)/(?P<digits>\d{1,10})(?:[/?#].*)?$",
    re.IGNORECASE,
)

_SET_URL_RE = re.compile(
    r"^https?://(?:www\.)?prts\.plus/(?:operation-set|set)/(?P<digits>\d{1,10})(?:[/?#].*)?$",
    re.IGNORECASE,
)


@dataclass(frozen=True, slots=True)
class ParsedCode:
    """Normalized representation of a prts.plus copilot or operation-set reference."""

    kind: CodeKind
    id: int
    code: str
    legacy_code: str
    url: str


def format_copilot_codes(
    copilot_id: int,
    *,
    site_base: str = DEFAULT_SITE_BASE,
) -> tuple[str, str, str]:
    """Return ``(code, legacy_code, url)`` for a copilot ID."""
    return (
        f"prts://{copilot_id}",
        f"maa://{copilot_id}",
        copilot_url(copilot_id, site_base=site_base),
    )


def format_set_codes(
    set_id: int,
    *,
    site_base: str = DEFAULT_SITE_BASE,
) -> tuple[str, str, str]:
    """Return ``(code, legacy_code, url)`` for an operation set ID."""
    return (
        f"prts://s{set_id}",
        f"maa://s{set_id}",
        set_url(set_id, site_base=site_base),
    )


def _invalid_code_error(raw: object, reason: str) -> MaacpError:
    return MaacpError(
        ErrorCode.SCHEMA_INVALID,
        f"Invalid prts.plus code {raw!r}: {reason}",
        details={"code": str(raw), "reason": reason},
        hint=(
            "Use prts://<id>, maa://<id>, https://prts.plus/operation/<id>, "
            "or pure numeric ID (for sets: prts://s<id>, maa://s<id>, maa://<id>s)."
        ),
    )


def parse_code(
    raw: str | int,
    *,
    expected_kind: CodeKind | None = None,
    site_base: str = DEFAULT_SITE_BASE,
) -> ParsedCode:
    """Parse any supported prts.plus short code, URL, or numeric ID.

    Raises:
        MaacpError: With ``ErrorCode.SCHEMA_INVALID`` if the input is malformed,
            zero/negative, exceeds 10 digits, has ambiguous ``s`` markers, or
            does not match ``expected_kind``.
    """
    if isinstance(raw, bool):
        raise _invalid_code_error(raw, "boolean is not a valid code")

    if isinstance(raw, int):
        if raw <= 0 or raw > 9_999_999_999:
            raise _invalid_code_error(raw, "numeric ID must be between 1 and 9999999999")
        kind: CodeKind = expected_kind or "copilot"
        return _build_parsed(kind, raw, site_base=site_base)

    if not isinstance(raw, str):
        raise _invalid_code_error(raw, f"unsupported type {type(raw).__name__}")

    text = raw.strip()
    if not text:
        raise _invalid_code_error(raw, "code cannot be empty")

    # 1. URL forms
    if m := _COPILOT_URL_RE.match(text):
        item_id = _parse_positive_int(raw, m.group("digits"))
        parsed = _build_parsed("copilot", item_id, site_base=site_base)
        return _enforce_expected_kind(raw, parsed, expected_kind)

    if m := _SET_URL_RE.match(text):
        item_id = _parse_positive_int(raw, m.group("digits"))
        parsed = _build_parsed("set", item_id, site_base=site_base)
        return _enforce_expected_kind(raw, parsed, expected_kind)

    # 2. Short code or pure numeric forms
    m = _SHORT_CODE_RE.match(text)
    if not m:
        raise _invalid_code_error(raw, "unrecognized code or URL format")

    prefix_s = m.group("prefix_s")
    suffix_s = m.group("suffix_s")
    scheme = m.group("scheme")
    digits = m.group("digits")

    if prefix_s and suffix_s:
        raise _invalid_code_error(raw, "cannot specify both leading and trailing 's' markers")

    # `prts://123s` is not a documented valid set form; legacy suffix `s` belongs to `maa://123s`
    if scheme and scheme.lower() == "prts" and suffix_s:
        raise _invalid_code_error(raw, "prts:// set codes must use prefix 's' (prts://s<id>)")

    num = _parse_positive_int(raw, digits)
    if prefix_s or suffix_s:
        kind = "set"
    elif scheme is None and expected_kind == "set":
        # Pure numeric ID passed to prts_set_get is treated as set ID
        kind = "set"
    else:
        kind = "copilot"

    parsed = _build_parsed(kind, num, site_base=site_base)
    return _enforce_expected_kind(raw, parsed, expected_kind)


def _parse_positive_int(raw: object, digits: str) -> int:
    value = int(digits)
    if value <= 0:
        raise _invalid_code_error(raw, "ID must be positive")
    return value


def _build_parsed(kind: CodeKind, item_id: int, *, site_base: str) -> ParsedCode:
    if kind == "set":
        code, legacy, url = format_set_codes(item_id, site_base=site_base)
    else:
        code, legacy, url = format_copilot_codes(item_id, site_base=site_base)
    return ParsedCode(kind=kind, id=item_id, code=code, legacy_code=legacy, url=url)


def _enforce_expected_kind(
    raw: object,
    parsed: ParsedCode,
    expected_kind: CodeKind | None,
) -> ParsedCode:
    if expected_kind is not None and parsed.kind != expected_kind:
        raise _invalid_code_error(
            raw,
            f"expected {expected_kind} code, got {parsed.kind} code ({parsed.code})",
        )
    return parsed


__all__ = [
    "CodeKind",
    "ParsedCode",
    "format_copilot_codes",
    "format_set_codes",
    "parse_code",
]
