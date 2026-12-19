# SPDX-License-Identifier: AGPL-3.0-only
"""Screenshot decoding, proportional scaling, and JPEG/PNG encoding via Pillow.

Strictly aligned with ARCHITECTURE.md §6.2 and MCP_SPEC.md §2.5.
"""

from __future__ import annotations

import io
from typing import Literal

from PIL import Image, UnidentifiedImageError

from maacp.errors import ErrorCode, MaacpError

ImageFormat = Literal["jpeg", "png"]

MIN_MAX_SIDE = 320
MAX_MAX_SIDE = 2560
DEFAULT_MAX_SIDE = 1280
DEFAULT_JPEG_QUALITY = 80
VALID_IMAGE_FORMATS: tuple[ImageFormat, ...] = ("jpeg", "png")


def validate_max_side(max_side: int) -> int:
    """Validate that `max_side` is an integer within `320..2560`."""
    if isinstance(max_side, bool) or not isinstance(max_side, int):
        raise MaacpError(
            ErrorCode.SCHEMA_INVALID,
            f"max_side must be an integer, got {max_side!r}",
            details={"max_side": max_side, "min": MIN_MAX_SIDE, "max": MAX_MAX_SIDE},
        )
    if max_side < MIN_MAX_SIDE or max_side > MAX_MAX_SIDE:
        raise MaacpError(
            ErrorCode.SCHEMA_INVALID,
            f"max_side must be between {MIN_MAX_SIDE} and {MAX_MAX_SIDE}, got {max_side}",
            details={"max_side": max_side, "min": MIN_MAX_SIDE, "max": MAX_MAX_SIDE},
            hint=f"max_side 须在 {MIN_MAX_SIDE}..{MAX_MAX_SIDE} 之间",
        )
    return max_side


def validate_image_format(image_format: str) -> ImageFormat:
    """Validate `image_format` is `'jpeg'` or `'png'`."""
    if image_format not in VALID_IMAGE_FORMATS:
        raise MaacpError(
            ErrorCode.SCHEMA_INVALID,
            f"Invalid image_format: {image_format!r}",
            details={"image_format": image_format, "allowed": list(VALID_IMAGE_FORMATS)},
            hint="image_format 必须为 jpeg 或 png",
        )
    return image_format


def validate_jpeg_quality(quality: int) -> int:
    """Validate JPEG quality is an integer within `1..100`."""
    if isinstance(quality, bool) or not isinstance(quality, int) or not (1 <= quality <= 100):
        raise MaacpError(
            ErrorCode.SCHEMA_INVALID,
            f"JPEG quality must be an integer in 1..100, got {quality!r}",
            details={"quality": quality, "min": 1, "max": 100},
        )
    return quality


def decode_image_size(raw_bytes: bytes) -> tuple[int, int]:
    """Decode raw PNG/image bytes and return `(width, height)`."""
    if not raw_bytes:
        raise MaacpError(
            ErrorCode.INTERNAL,
            "Screenshot image bytes are empty",
        )
    try:
        with Image.open(io.BytesIO(raw_bytes)) as img:
            w, h = img.size
            return (int(w), int(h))
    except (UnidentifiedImageError, OSError, ValueError) as exc:
        raise MaacpError(
            ErrorCode.INTERNAL,
            f"Failed to decode screenshot image: {exc}",
        ) from exc


def compute_scaled_size(width: int, height: int, max_side: int) -> tuple[int, int]:
    """Compute proportionally scaled `(w, h)` without upscaling."""
    longest = max(width, height)
    if longest <= max_side:
        return (width, height)
    scale = max_side / longest
    new_w = max(1, round(width * scale))
    new_h = max(1, round(height * scale))
    return (int(new_w), int(new_h))


def encode_screenshot(
    png_bytes: bytes,
    *,
    max_side: int = DEFAULT_MAX_SIDE,
    image_format: ImageFormat = "jpeg",
    quality: int = DEFAULT_JPEG_QUALITY,
) -> tuple[bytes, str, int, int]:
    """Decode PNG bytes, scale proportionally to `max_side`, and encode as JPEG or PNG.

    Returns:
        `(encoded_bytes, mime_type, width, height)`
    """
    validated_max_side = validate_max_side(max_side)
    fmt = validate_image_format(image_format)
    validated_quality = validate_jpeg_quality(quality)

    if not png_bytes:
        raise MaacpError(
            ErrorCode.INTERNAL,
            "Screenshot image bytes are empty",
        )

    try:
        with Image.open(io.BytesIO(png_bytes)) as img:
            img.load()
            orig_w, orig_h = img.size
            target_w, target_h = compute_scaled_size(orig_w, orig_h, validated_max_side)

            working = img
            if (target_w, target_h) != (orig_w, orig_h):
                working = img.resize((target_w, target_h), Image.Resampling.LANCZOS)

            buf = io.BytesIO()
            if fmt == "jpeg":
                if working.mode in ("RGBA", "LA") or (
                    working.mode == "P" and "transparency" in working.info
                ):
                    rgba = working.convert("RGBA")
                    bg = Image.new("RGB", rgba.size, (0, 0, 0))
                    bg.paste(rgba, mask=rgba.getchannel("A"))
                    rgb = bg
                elif working.mode != "RGB":
                    rgb = working.convert("RGB")
                else:
                    rgb = working
                rgb.save(buf, format="JPEG", quality=validated_quality, optimize=True)
                mime_type = "image/jpeg"
            else:
                working.save(buf, format="PNG", optimize=True)
                mime_type = "image/png"

            return (buf.getvalue(), mime_type, target_w, target_h)
    except MaacpError:
        raise
    except (UnidentifiedImageError, OSError, ValueError) as exc:
        raise MaacpError(
            ErrorCode.INTERNAL,
            f"Failed to decode or encode screenshot image: {exc}",
        ) from exc


__all__ = [
    "DEFAULT_JPEG_QUALITY",
    "DEFAULT_MAX_SIDE",
    "MAX_MAX_SIDE",
    "MIN_MAX_SIDE",
    "VALID_IMAGE_FORMATS",
    "ImageFormat",
    "compute_scaled_size",
    "decode_image_size",
    "encode_screenshot",
    "validate_image_format",
    "validate_jpeg_quality",
    "validate_max_side",
]
