# SPDX-License-Identifier: AGPL-3.0-only
"""Unit tests for untrusted author text sanitization, truncation, and attribution."""

from __future__ import annotations

from maacp.prts.sanitize import (
    MAX_COMMENT_LEN,
    MAX_DETAILS_LEN,
    MAX_TITLE_LEN,
    MAX_USERNAME_LEN,
    build_attribution,
    sanitize_text,
    sanitize_username,
    strip_dangerous_chars,
    wrap_comment_author_text,
    wrap_copilot_author_text,
    wrap_set_author_text,
    wrap_user_author_text,
)


def test_strip_zero_width_bidi_and_control_chars() -> None:
    # Includes ZWSP, ZWNJ, ZWJ, LRM, RLM, LRE..RLO, LRI..PDI, BOM, NUL, BEL, ESC
    malicious = (
        "\ufeffHello\u200b\u200c\u200d\u200e\u200f"
        "\u202a\u202b\u202c\u202d\u202e"
        "\u2060\u2066\u2067\u2068\u2069"
        "\x00\x07\x1bWorld\x7f"
    )
    cleaned = strip_dangerous_chars(malicious, allow_newlines=False)
    assert cleaned == "HelloWorld"


def test_multiline_preserves_newlines_singleline_collapses() -> None:
    text = "line1\r\nline2\t\tline3\nline4"
    assert strip_dangerous_chars(text, allow_newlines=False) == "line1 line2 line3 line4"
    assert strip_dangerous_chars(text, allow_newlines=True) == "line1\nline2  line3\nline4"


def test_truncation_limits_and_ellipsis() -> None:
    long_title = "标" * (MAX_TITLE_LEN + 50)
    long_details = "详" * (MAX_DETAILS_LEN + 100)
    long_comment = "评" * (MAX_COMMENT_LEN + 50)
    long_user = "名" * (MAX_USERNAME_LEN + 20)

    copilot_at = wrap_copilot_author_text(long_title, long_details)
    assert copilot_at["untrusted"] is True
    assert len(copilot_at["title"]) == MAX_TITLE_LEN
    assert copilot_at["title"].endswith("…")
    assert len(copilot_at["details"]) == MAX_DETAILS_LEN
    assert copilot_at["details"].endswith("…")

    comment_at = wrap_comment_author_text(long_comment)
    assert comment_at["untrusted"] is True
    assert len(comment_at["message"]) == MAX_COMMENT_LEN
    assert comment_at["message"].endswith("…")

    safe_u = sanitize_username(long_user)
    assert len(safe_u) == MAX_USERNAME_LEN
    assert safe_u.endswith("…")


def test_wrap_set_and_user_and_attribution() -> None:
    set_at = wrap_set_author_text("集合\u202e标题", "描述\u200b内容")
    assert set_at == {"untrusted": True, "name": "集合标题", "description": "描述内容"}

    user_at = wrap_user_author_text("作者\u200b名")
    assert user_at == {"untrusted": True, "user_name": "作者名"}

    attr = build_attribution(
        "dragove\u202e",
        1,
        url="https://prts.plus/operation/20304",
        role="uploader",
    )
    assert attr == {
        "uploader": "dragove",
        "uploader_id": "1",
        "url": "https://prts.plus/operation/20304",
    }

    creator_attr = build_attribution(
        "XHuangGe",
        "56771",
        url="https://prts.plus/operation-set/61525",
        role="creator",
    )
    assert creator_attr == {
        "creator": "XHuangGe",
        "creator_id": "56771",
        "url": "https://prts.plus/operation-set/61525",
    }


def test_none_or_empty_returns_empty_string() -> None:
    assert sanitize_text(None, max_len=10) == ""
    assert sanitize_text("", max_len=10) == ""
