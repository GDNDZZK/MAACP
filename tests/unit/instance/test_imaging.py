# SPDX-License-Identifier: AGPL-3.0-only
"""Unit tests for `maacp.instance.imaging` (Pillow scaling & JPEG/PNG encoding)."""

from __future__ import annotations

import io

import pytest
from PIL import Image

from maacp.errors import ErrorCode, MaacpError
from maacp.instance.imaging import (
    DEFAULT_JPEG_QUALITY,
    DEFAULT_MAX_SIDE,
    compute_scaled_size,
    decode_image_size,
    encode_screenshot,
)


def _make_png(
    w: int,
    h: int,
    *,
    mode: str = "RGB",
    color: tuple[int, ...] = (64, 128, 192),
) -> bytes:
    buf = io.BytesIO()
    img = Image.new(mode, (w, h), color=color)
    img.save(buf, format="PNG")
    return buf.getvalue()


def test_decode_image_size_valid_and_invalid() -> None:
    raw = _make_png(1920, 1080)
    assert decode_image_size(raw) == (1920, 1080)

    with pytest.raises(MaacpError) as exc_empty:
        decode_image_size(b"")
    assert exc_empty.value.code == ErrorCode.INTERNAL

    with pytest.raises(MaacpError) as exc_bad:
        decode_image_size(b"not-a-valid-png")
    assert exc_bad.value.code == ErrorCode.INTERNAL


def test_encode_screenshot_scales_landscape_and_portrait() -> None:
    # Landscape 1920x1080 -> max_side=1280 => 1280x720 JPEG
    raw_land = _make_png(1920, 1080)
    out, mime, w, h = encode_screenshot(
        raw_land,
        max_side=DEFAULT_MAX_SIDE,
        image_format="jpeg",
        quality=DEFAULT_JPEG_QUALITY,
    )
    assert mime == "image/jpeg"
    assert (w, h) == (1280, 720)
    with Image.open(io.BytesIO(out)) as decoded:
        assert decoded.format == "JPEG"
        assert decoded.size == (1280, 720)

    # Portrait 1080x1920 -> max_side=640 => 360x640 PNG
    raw_port = _make_png(1080, 1920)
    out_p, mime_p, wp, hp = encode_screenshot(raw_port, max_side=640, image_format="png")
    assert mime_p == "image/png"
    assert (wp, hp) == (360, 640)
    with Image.open(io.BytesIO(out_p)) as decoded_p:
        assert decoded_p.format == "PNG"
        assert decoded_p.size == (360, 640)


def test_encode_screenshot_never_upscales() -> None:
    raw_small = _make_png(640, 360)
    out, mime, w, h = encode_screenshot(raw_small, max_side=1280, image_format="jpeg")
    assert mime == "image/jpeg"
    assert (w, h) == (640, 360)
    assert decode_image_size(out) == (640, 360)


def test_encode_screenshot_rgba_and_palette_to_jpeg() -> None:
    raw_rgba = _make_png(800, 450, mode="RGBA", color=(100, 150, 200, 128))
    out, mime, w, h = encode_screenshot(raw_rgba, max_side=640, image_format="jpeg")
    assert mime == "image/jpeg"
    assert (w, h) == (640, 360)
    with Image.open(io.BytesIO(out)) as decoded:
        assert decoded.format == "JPEG"
        assert decoded.mode == "RGB"

    # Grayscale mode -> JPEG
    buf = io.BytesIO()
    Image.new("L", (400, 200), color=120).save(buf, format="PNG")
    out_l, mime_l, wl, hl = encode_screenshot(buf.getvalue(), max_side=320, image_format="jpeg")
    assert mime_l == "image/jpeg"
    assert (wl, hl) == (320, 160)
    assert decode_image_size(out_l) == (320, 160)


def test_encode_screenshot_validation_errors() -> None:
    raw = _make_png(1280, 720)

    for bad_max_side in (319, 2561, 0, -100, True):
        with pytest.raises(MaacpError) as exc_info:
            encode_screenshot(raw, max_side=bad_max_side)
        assert exc_info.value.code == ErrorCode.SCHEMA_INVALID

    with pytest.raises(MaacpError) as exc_fmt:
        encode_screenshot(raw, image_format="webp")  # type: ignore[arg-type]
    assert exc_fmt.value.code == ErrorCode.SCHEMA_INVALID

    for bad_q in (0, 101, -1, False):
        with pytest.raises(MaacpError) as exc_q:
            encode_screenshot(raw, quality=bad_q)
        assert exc_q.value.code == ErrorCode.SCHEMA_INVALID

    with pytest.raises(MaacpError) as exc_corrupt:
        encode_screenshot(b"corrupt")
    assert exc_corrupt.value.code == ErrorCode.INTERNAL


def test_compute_scaled_size_boundaries() -> None:
    assert compute_scaled_size(1280, 720, 1280) == (1280, 720)
    assert compute_scaled_size(2560, 1440, 2560) == (2560, 1440)
    assert compute_scaled_size(1280, 720, 320) == (320, 180)
