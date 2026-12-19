# SPDX-License-Identifier: AGPL-3.0-only
"""Unit tests for `maacp.instance.coords` (3-space coordinate mapper)."""

from __future__ import annotations

import pytest

from maacp.errors import ErrorCode, MaacpError
from maacp.instance.coords import DEFAULT_CORE_FRAME, CoordMapper, validate_coord_space
from maacp.worker.protocol import Size2D


def test_default_sizes_and_fallbacks() -> None:
    mapper = CoordMapper()
    assert mapper.core_frame == DEFAULT_CORE_FRAME
    # Before any screenshot is sent, screenshot space falls back to core
    assert mapper.effective_screenshot_size == Size2D(1280, 720)
    # Before device resolution is set, device falls back to core
    assert mapper.effective_device_size == Size2D(1280, 720)
    assert mapper.to_core(640, 360, coord_space="screenshot") == (640, 360)
    assert mapper.to_device(640, 360, coord_space="screenshot") == (640, 360)


def test_three_space_conversions_exact_ratios() -> None:
    mapper = CoordMapper(
        core_frame=Size2D(1280, 720),
        device_resolution=Size2D(1920, 1080),
        last_screenshot=Size2D(640, 360),
    )

    # screenshot (640x360) -> core (1280x720) = 2x
    assert mapper.to_core(320, 180, coord_space="screenshot") == (640, 360)
    assert mapper.to_core(0, 0, coord_space="screenshot") == (0, 0)

    # screenshot (640x360) -> device (1920x1080) = 3x
    assert mapper.to_device(320, 180, coord_space="screenshot") == (960, 540)

    # core (1280x720) -> device (1920x1080) = 1.5x
    assert mapper.to_device(640, 360, coord_space="core") == (960, 540)

    # device (1920x1080) -> core (1280x720) & screenshot (640x360)
    assert mapper.to_core(960, 540, coord_space="device") == (640, 360)
    assert mapper.to_screenshot(960, 540, coord_space="device") == (320, 180)
    assert mapper.to_screenshot(640, 360, coord_space="core") == (320, 180)

    # Identity mappings
    assert mapper.map_point(123, 45, src="core", dst="core") == (123, 45)
    assert mapper.map_point(123, 45, src="device", dst="device") == (123, 45)
    assert mapper.map_point(123, 45, src="screenshot", dst="screenshot") == (123, 45)


def test_edge_pixel_clamping_and_round_trip() -> None:
    mapper = CoordMapper(
        core_frame=Size2D(1280, 720),
        device_resolution=Size2D(2560, 1440),
        last_screenshot=Size2D(640, 360),
    )
    dx, dy = mapper.to_device(639, 359, coord_space="screenshot")
    assert 0 <= dx < 2560
    assert 0 <= dy < 1440
    # Round-trip back to screenshot space lands on the original pixel
    assert mapper.to_screenshot(dx, dy, coord_space="device") == (639, 359)


def test_map_swipe_maps_both_endpoints_to_device() -> None:
    mapper = CoordMapper(
        core_frame=Size2D(1280, 720),
        device_resolution=Size2D(1920, 1080),
        last_screenshot=Size2D(640, 360),
    )
    assert mapper.map_swipe(100, 50, 500, 300, coord_space="screenshot") == (300, 150, 1500, 900)
    assert mapper.map_swipe(640, 360, 1280 - 1, 720 - 1, coord_space="core") == (
        960,
        540,
        1918,
        1078,
    )


def test_update_device_resolution_landscape_swap() -> None:
    mapper = CoordMapper()
    # Portrait wm size swapped to landscape
    res = mapper.update_device_resolution(1080, 1920, landscape=True)
    assert res == Size2D(1920, 1080)
    assert mapper.device_resolution == Size2D(1920, 1080)

    # Already landscape remains unchanged
    res2 = mapper.update_device_resolution(2560, 1440, landscape=True)
    assert res2 == Size2D(2560, 1440)

    # landscape=False preserves portrait
    res3 = mapper.update_device_resolution(720, 1280, landscape=False)
    assert res3 == Size2D(720, 1280)


def test_update_and_reset_screenshot_size() -> None:
    mapper = CoordMapper(core_frame=Size2D(1280, 720))
    mapper.update_screenshot_size(800, 450)
    assert mapper.size_for("screenshot") == Size2D(800, 450)
    mapper.reset_screenshot_size()
    assert mapper.size_for("screenshot") == Size2D(1280, 720)


def test_bounds_validation_errors() -> None:
    mapper = CoordMapper(
        core_frame=Size2D(1280, 720),
        device_resolution=Size2D(1920, 1080),
        last_screenshot=Size2D(640, 360),
    )

    for bad_x, bad_y in [(-1, 0), (0, -1), (640, 0), (0, 360), (999, 999)]:
        with pytest.raises(MaacpError) as exc_info:
            mapper.to_core(bad_x, bad_y, coord_space="screenshot")
        assert exc_info.value.code == ErrorCode.SCHEMA_INVALID
        assert exc_info.value.details is not None
        assert exc_info.value.details["coord_space"] == "screenshot"

    # Booleans rejected even though bool is a subclass of int
    with pytest.raises(MaacpError) as exc_bool:
        mapper.validate_point(True, 10, coord_space="core")
    assert exc_bool.value.code == ErrorCode.SCHEMA_INVALID


def test_invalid_coord_space_and_sizes() -> None:
    with pytest.raises(MaacpError) as exc_space:
        validate_coord_space("window")
    assert exc_space.value.code == ErrorCode.SCHEMA_INVALID

    with pytest.raises(MaacpError) as exc_zero:
        CoordMapper(core_frame=Size2D(0, 720))
    assert exc_zero.value.code == ErrorCode.SCHEMA_INVALID

    mapper = CoordMapper()
    with pytest.raises(MaacpError) as exc_neg:
        mapper.update_screenshot_size(640, -10)
    assert exc_neg.value.code == ErrorCode.SCHEMA_INVALID


def test_self_check_aspect_match_and_mismatch() -> None:
    mapper = CoordMapper(
        core_frame=Size2D(1280, 720),
        device_resolution=Size2D(1920, 1080),
    )
    report = mapper.self_check()
    assert report["ratio_x"] == 1.5
    assert report["ratio_y"] == 1.5
    assert report["aspect_match"] is True

    # Ultrawide vs 16:9 triggers aspect_match=False
    mapper.update_device_resolution(2400, 1080)
    report_wide = mapper.self_check()
    assert report_wide["aspect_match"] is False
