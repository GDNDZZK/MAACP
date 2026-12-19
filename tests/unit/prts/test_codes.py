# SPDX-License-Identifier: AGPL-3.0-only
"""Unit tests for prts.plus short code and URL parser (P4)."""

from __future__ import annotations

import pytest

from maacp.errors import ErrorCode, MaacpError
from maacp.prts.codes import parse_code


@pytest.mark.parametrize(
    ("raw", "expected_kind", "expected_id", "expected_code", "expected_legacy"),
    [
        ("prts://20304", "copilot", 20304, "prts://20304", "maa://20304"),
        ("PRTS://20304", "copilot", 20304, "prts://20304", "maa://20304"),
        ("maa://20304", "copilot", 20304, "prts://20304", "maa://20304"),
        ("20304", "copilot", 20304, "prts://20304", "maa://20304"),
        (20304, "copilot", 20304, "prts://20304", "maa://20304"),
        (
            "https://prts.plus/operation/20304",
            "copilot",
            20304,
            "prts://20304",
            "maa://20304",
        ),
        (
            "https://prts.plus/operation/20304?from=share#top",
            "copilot",
            20304,
            "prts://20304",
            "maa://20304",
        ),
        ("  prts://20304  ", "copilot", 20304, "prts://20304", "maa://20304"),
        ("prts://s61525", "set", 61525, "prts://s61525", "maa://s61525"),
        ("maa://s61525", "set", 61525, "prts://s61525", "maa://s61525"),
        ("maa://61525s", "set", 61525, "prts://s61525", "maa://s61525"),
        ("s61525", "set", 61525, "prts://s61525", "maa://s61525"),
        ("61525s", "set", 61525, "prts://s61525", "maa://s61525"),
        (
            "https://prts.plus/operation-set/61525",
            "set",
            61525,
            "prts://s61525",
            "maa://s61525",
        ),
    ],
)
def test_parse_valid_codes(
    raw: str | int,
    expected_kind: str,
    expected_id: int,
    expected_code: str,
    expected_legacy: str,
) -> None:
    parsed = parse_code(raw)
    assert parsed.kind == expected_kind
    assert parsed.id == expected_id
    assert parsed.code == expected_code
    assert parsed.legacy_code == expected_legacy
    if expected_kind == "copilot":
        assert parsed.url == f"https://prts.plus/operation/{expected_id}"
    else:
        assert parsed.url == f"https://prts.plus/operation-set/{expected_id}"


def test_numeric_id_with_expected_set_kind() -> None:
    parsed_str = parse_code("61525", expected_kind="set")
    assert parsed_str.kind == "set"
    assert parsed_str.code == "prts://s61525"

    parsed_int = parse_code(61525, expected_kind="set")
    assert parsed_int.kind == "set"
    assert parsed_int.id == 61525


@pytest.mark.parametrize(
    "bad_input",
    [
        "",
        "   ",
        "0",
        0,
        -123,
        True,
        "12345678901",  # 11 digits > 10
        "prts://s123s",  # both leading and trailing s
        "maa://s123s",
        "prts://123s",  # trailing s only allowed on legacy maa:// or bare form
        "http://evil.example/operation/12345",
        "https://prts.plus/operation/abc",
        "ftp://12345",
        "not-a-code",
    ],
)
def test_parse_invalid_codes_raise_schema_invalid(bad_input: object) -> None:
    with pytest.raises(MaacpError) as exc_info:
        parse_code(bad_input)  # type: ignore[arg-type]
    assert exc_info.value.code == ErrorCode.SCHEMA_INVALID


def test_expected_kind_mismatch_raises() -> None:
    with pytest.raises(MaacpError) as exc_info:
        parse_code("prts://s123", expected_kind="copilot")
    assert exc_info.value.code == ErrorCode.SCHEMA_INVALID

    with pytest.raises(MaacpError) as exc_info2:
        parse_code("prts://123", expected_kind="set")
    assert exc_info2.value.code == ErrorCode.SCHEMA_INVALID
