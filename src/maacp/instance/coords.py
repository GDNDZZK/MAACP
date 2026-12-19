# SPDX-License-Identifier: AGPL-3.0-only
"""Three-space coordinate mapper (`screenshot` / `core` / `device`).

Strictly aligned with ARCHITECTURE.md §4.5 and MCP_SPEC.md §2.5:
- `core`: MaaCore image frame coordinates (`AsstGetImage` / `AsstAsyncClick`, usually 1280x720).
- `device`: Physical device screenshot resolution (`ConnectionInfo.ResolutionGot` or `wm size`
  swapped to landscape). Used by `adb shell input swipe`.
- `screenshot`: Pixel coordinates of the most recent scaled frame returned to the agent by
  `device_control screenshot`. Falls back to `core` when no screenshot has been returned yet.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Literal

from maacp.errors import ErrorCode, MaacpError
from maacp.worker.protocol import Size2D

CoordSpace = Literal["screenshot", "core", "device"]
VALID_COORD_SPACES: tuple[CoordSpace, ...] = ("screenshot", "core", "device")
DEFAULT_CORE_FRAME = Size2D(1280, 720)


def validate_coord_space(coord_space: str) -> CoordSpace:
    """Validate and narrow a coordinate space name."""
    if coord_space not in VALID_COORD_SPACES:
        raise MaacpError(
            ErrorCode.SCHEMA_INVALID,
            f"Invalid coord_space: {coord_space!r}",
            details={"coord_space": coord_space, "allowed": list(VALID_COORD_SPACES)},
            hint="coord_space 必须为 screenshot、core 或 device",
        )
    return coord_space


def _validate_size(w: int, h: int, *, label: str) -> Size2D:
    if (
        isinstance(w, bool)
        or isinstance(h, bool)
        or not isinstance(w, int)
        or not isinstance(h, int)
    ):
        raise MaacpError(
            ErrorCode.SCHEMA_INVALID,
            f"{label} dimensions must be integers, got ({w!r}, {h!r})",
            details={"label": label, "w": w, "h": h},
        )
    if w <= 0 or h <= 0:
        raise MaacpError(
            ErrorCode.SCHEMA_INVALID,
            f"{label} dimensions must be positive, got {w}x{h}",
            details={"label": label, "w": w, "h": h},
        )
    return Size2D(w=w, h=h)


def _scale_axis(value: int, src_len: int, dst_len: int) -> int:
    """Scale an integer coordinate proportionally and clamp to `[0, dst_len - 1]`."""
    if src_len == dst_len:
        return value
    scaled = round(value * dst_len / src_len)
    if scaled < 0:
        return 0
    if scaled >= dst_len:
        return dst_len - 1
    return int(scaled)


@dataclass(slots=True)
class CoordMapper:
    """Tracks frame sizes and performs exact integer conversions across 3 coordinate spaces.

    Implements V1 main path (`ARCHITECTURE.md` §4.5):
    - `click` maps coordinates into `core` space (`AsstAsyncClick`).
    - `swipe` maps coordinates into `device` space (`adb shell input swipe`).
    """

    core_frame: Size2D = DEFAULT_CORE_FRAME
    device_resolution: Size2D | None = None
    last_screenshot: Size2D | None = None

    def __post_init__(self) -> None:
        self.core_frame = _validate_size(
            self.core_frame.w,
            self.core_frame.h,
            label="core_frame",
        )
        if self.device_resolution is not None:
            self.device_resolution = _validate_size(
                self.device_resolution.w,
                self.device_resolution.h,
                label="device_resolution",
            )
        if self.last_screenshot is not None:
            self.last_screenshot = _validate_size(
                self.last_screenshot.w,
                self.last_screenshot.h,
                label="last_screenshot",
            )

    @property
    def effective_screenshot_size(self) -> Size2D:
        """Return last returned screenshot size, falling back to `core_frame` (MCP_SPEC §2.5)."""
        return self.last_screenshot if self.last_screenshot is not None else self.core_frame

    @property
    def effective_device_size(self) -> Size2D:
        """Return known device resolution, falling back to `core_frame` if unknown."""
        return self.device_resolution if self.device_resolution is not None else self.core_frame

    def update_core_frame(self, w: int, h: int) -> Size2D:
        """Record the pixel dimensions of frames returned by `AsstGetImage`."""
        self.core_frame = _validate_size(w, h, label="core_frame")
        return self.core_frame

    def update_device_resolution(self, w: int, h: int, *, landscape: bool = False) -> Size2D:
        """Record physical device resolution, optionally normalizing portrait to landscape."""
        size = _validate_size(w, h, label="device_resolution")
        if landscape and size.h > size.w:
            size = Size2D(w=size.h, h=size.w)
        self.device_resolution = size
        return size

    def update_screenshot_size(self, w: int, h: int) -> Size2D:
        """Record dimensions of the latest scaled screenshot sent to the agent."""
        self.last_screenshot = _validate_size(w, h, label="last_screenshot")
        return self.last_screenshot

    def reset_screenshot_size(self) -> None:
        """Clear the last screenshot size (e.g. on reconnect or resolution change)."""
        self.last_screenshot = None

    def size_for(self, coord_space: CoordSpace) -> Size2D:
        """Return the active `(w, h)` bounds for the requested coordinate space."""
        space = validate_coord_space(coord_space)
        if space == "screenshot":
            return self.effective_screenshot_size
        if space == "core":
            return self.core_frame
        return self.effective_device_size

    def validate_point(self, x: int, y: int, *, coord_space: CoordSpace) -> tuple[int, int]:
        """Validate that integer `(x, y)` lies strictly within `[0, w) x [0, h)`."""
        if (
            isinstance(x, bool)
            or isinstance(y, bool)
            or not isinstance(x, int)
            or not isinstance(y, int)
        ):
            raise MaacpError(
                ErrorCode.SCHEMA_INVALID,
                f"Coordinates must be integers, got ({x!r}, {y!r})",
                details={"x": x, "y": y, "coord_space": coord_space},
            )
        bounds = self.size_for(coord_space)
        if x < 0 or x >= bounds.w or y < 0 or y >= bounds.h:
            raise MaacpError(
                ErrorCode.SCHEMA_INVALID,
                f"Coordinate ({x}, {y}) is out of bounds for {coord_space} "
                f"({bounds.w}x{bounds.h})",
                details={
                    "x": x,
                    "y": y,
                    "coord_space": coord_space,
                    "width": bounds.w,
                    "height": bounds.h,
                    "max_x": bounds.w - 1,
                    "max_y": bounds.h - 1,
                },
                hint=f"坐标须在 0..{bounds.w - 1} x 0..{bounds.h - 1} 范围内",
            )
        return (x, y)

    def map_point(
        self,
        x: int,
        y: int,
        *,
        src: CoordSpace,
        dst: CoordSpace,
        validate: bool = True,
    ) -> tuple[int, int]:
        """Convert an integer point from `src` coordinate space into `dst` coordinate space."""
        src_space = validate_coord_space(src)
        dst_space = validate_coord_space(dst)
        if validate:
            self.validate_point(x, y, coord_space=src_space)
        src_size = self.size_for(src_space)
        dst_size = self.size_for(dst_space)
        if src_size == dst_size:
            return (x, y)
        return (
            _scale_axis(x, src_size.w, dst_size.w),
            _scale_axis(y, src_size.h, dst_size.h),
        )

    def to_core(
        self,
        x: int,
        y: int,
        *,
        coord_space: CoordSpace = "screenshot",
        validate: bool = True,
    ) -> tuple[int, int]:
        """Map a point from `coord_space` into MaaCore (`core`) coordinates for `click`."""
        return self.map_point(x, y, src=coord_space, dst="core", validate=validate)

    def to_device(
        self,
        x: int,
        y: int,
        *,
        coord_space: CoordSpace = "screenshot",
        validate: bool = True,
    ) -> tuple[int, int]:
        """Map a point from `coord_space` into physical `device` coordinates for `swipe`."""
        return self.map_point(x, y, src=coord_space, dst="device", validate=validate)

    def to_screenshot(
        self,
        x: int,
        y: int,
        *,
        coord_space: CoordSpace = "core",
        validate: bool = True,
    ) -> tuple[int, int]:
        """Map a point from `coord_space` into the latest `screenshot` coordinates."""
        return self.map_point(x, y, src=coord_space, dst="screenshot", validate=validate)

    def map_swipe(
        self,
        x1: int,
        y1: int,
        x2: int,
        y2: int,
        *,
        coord_space: CoordSpace = "screenshot",
        validate: bool = True,
    ) -> tuple[int, int, int, int]:
        """Map both endpoints of a swipe from `coord_space` into `device` coordinates."""
        dx1, dy1 = self.to_device(x1, y1, coord_space=coord_space, validate=validate)
        dx2, dy2 = self.to_device(x2, y2, coord_space=coord_space, validate=validate)
        return (dx1, dy1, dx2, dy2)

    def scale_ratio(self) -> tuple[float, float]:
        """Return `(device_w / core_w, device_h / core_h)` ratio for connection self-check."""
        dev = self.effective_device_size
        return (dev.w / self.core_frame.w, dev.h / self.core_frame.h)

    def self_check(self, *, aspect_tolerance: float = 0.02) -> dict[str, Any]:
        """Compare core frame size against device resolution after connect (ARCHITECTURE §4.5)."""
        ratio_x, ratio_y = self.scale_ratio()
        dev = self.effective_device_size
        core_aspect = self.core_frame.w / self.core_frame.h
        dev_aspect = dev.w / dev.h
        aspect_diff = abs(core_aspect - dev_aspect)
        return {
            "core_frame": self.core_frame.to_dict(),
            "device_resolution": (
                self.device_resolution.to_dict() if self.device_resolution is not None else None
            ),
            "last_screenshot": (
                self.last_screenshot.to_dict() if self.last_screenshot is not None else None
            ),
            "ratio_x": round(ratio_x, 6),
            "ratio_y": round(ratio_y, 6),
            "aspect_match": aspect_diff <= aspect_tolerance,
        }


__all__ = [
    "DEFAULT_CORE_FRAME",
    "VALID_COORD_SPACES",
    "CoordMapper",
    "CoordSpace",
    "validate_coord_space",
]
