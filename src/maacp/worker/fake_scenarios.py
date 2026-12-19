# SPDX-License-Identifier: AGPL-3.0-only
"""JSONL fake scenario loader, minimal PNG generator, and AsstMsg event recorder.

Supports `FakeBackend` scenario playback (ARCHITECTURE.md §4.1, IMPLEMENTATION_PLAN.md §3 W1)
and `MAACP_RECORD_EVENTS=1` raw `AsstMsg` recording (IMPLEMENTATION_PLAN.md §3 W11).
"""

from __future__ import annotations

import json
import os
import struct
import threading
import zlib
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from maacp.worker.backend import FakeScenarioEvent

ENV_RECORD_EVENTS = "MAACP_RECORD_EVENTS"
ENV_RECORD_EVENTS_FILE = "MAACP_RECORD_EVENTS_FILE"
ENV_RECORD_EVENTS_DIR = "MAACP_RECORD_EVENTS_DIR"
ENV_FAKE_SCENARIOS_DIR = "MAACP_FAKE_SCENARIOS_DIR"

PNG_SIGNATURE = b"\x89PNG\r\n\x1a\n"

SUPPORTED_DIRECTIVES: frozenset[str] = frozenset(
    {
        "crash_after",
        "hang_after",
        "connect_fail",
        "append_fail",
        "disconnect_after",
        "slow_ms",
        "set_params_fail",
        "screencap_fail",
    }
)


# ---------------------------------------------------------------------------
# Minimal valid PNG builder & header parser
# ---------------------------------------------------------------------------


def _png_chunk(chunk_type: bytes, data: bytes) -> bytes:
    crc = zlib.crc32(chunk_type + data) & 0xFFFFFFFF
    return struct.pack(">I", len(data)) + chunk_type + data + struct.pack(">I", crc)


def make_minimal_png(
    width: int = 1280,
    height: int = 720,
    rgb: tuple[int, int, int] = (24, 32, 48),
) -> bytes:
    """Create a valid, Pillow-decodable solid-color RGB PNG byte stream."""
    if width <= 0 or height <= 0:
        raise ValueError(f"PNG dimensions must be positive, got {width}x{height}")
    r, g, b = (int(c) & 0xFF for c in rgb)
    ihdr = struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)
    # Filter type 0 (None) + RGB pixels per scanline
    row = b"\x00" + bytes((r, g, b)) * width
    raw = row * height
    compressed = zlib.compress(raw, level=6)
    return (
        PNG_SIGNATURE
        + _png_chunk(b"IHDR", ihdr)
        + _png_chunk(b"IDAT", compressed)
        + _png_chunk(b"IEND", b"")
    )


def parse_png_dimensions(data: bytes) -> tuple[int, int] | None:
    """Extract `(width, height)` from a PNG IHDR header without external dependencies."""
    if len(data) < 24 or data[:8] != PNG_SIGNATURE or data[12:16] != b"IHDR":
        return None
    width, height = struct.unpack(">II", data[16:24])
    if width <= 0 or height <= 0:
        return None
    return int(width), int(height)


# Pre-built valid 1280x720 PNG bytes (~2.5 KB) matching MaaCore's Core coordinate space
MINIMAL_PNG_BYTES: bytes = make_minimal_png(1280, 720)


# ---------------------------------------------------------------------------
# Scenario directives & JSONL loader
# ---------------------------------------------------------------------------


@dataclass(slots=True)
class ScenarioDirectives:
    """Parsed control directives extracted from a scenario event list."""

    crash_after: int | None = None
    hang_after: int | None = None
    disconnect_after: int | None = None
    connect_fail: str | bool = False
    append_fail: str | bool = False
    set_params_fail: str | bool = False
    screencap_fail: str | bool = False
    slow_ms: int = 0


def _coerce_int(value: Any, default: int = 0) -> int:
    if value is None:
        return default
    return int(value)


def _coerce_bool_or_str(value: Any) -> str | bool:
    if value is None:
        return True
    if isinstance(value, bool):
        return value
    text = str(value).strip()
    if text.lower() in {"0", "false", "no", "off"}:
        return False
    if text.lower() in {"1", "true", "yes", "on", ""}:
        return True
    return text


def extract_directives(
    items: Sequence[FakeScenarioEvent],
) -> tuple[ScenarioDirectives, list[FakeScenarioEvent]]:
    """Split a scenario stream into `(ScenarioDirectives, playable_events)`."""
    directives = ScenarioDirectives()
    events: list[FakeScenarioEvent] = []

    for item in items:
        if item.directive is not None:
            name = item.directive.strip().lower()
            arg = item.directive_arg
            if name == "crash_after":
                directives.crash_after = _coerce_int(arg, default=0)
            elif name == "hang_after":
                directives.hang_after = _coerce_int(arg, default=0)
            elif name == "disconnect_after":
                directives.disconnect_after = _coerce_int(arg, default=0)
            elif name == "connect_fail":
                directives.connect_fail = _coerce_bool_or_str(arg)
            elif name == "append_fail":
                directives.append_fail = _coerce_bool_or_str(arg)
            elif name == "set_params_fail":
                directives.set_params_fail = _coerce_bool_or_str(arg)
            elif name == "screencap_fail":
                directives.screencap_fail = _coerce_bool_or_str(arg)
            elif name == "slow_ms":
                directives.slow_ms = max(0, _coerce_int(arg, default=0))
            else:
                raise ValueError(f"Unsupported fake scenario directive: {item.directive!r}")
        else:
            events.append(item)

    return directives, events


def parse_inline_scenario(spec: str) -> list[FakeScenarioEvent] | None:
    """Parse inline scenario spec such as `'default'`, `'connect_fail'`, `'crash_after=2'`.

    Returns `None` when `spec` does not match an inline spec and should be treated
    as a JSONL file path or fixture name instead.
    """
    from maacp.worker.backend import FakeScenarioEvent

    cleaned = spec.strip()
    if not cleaned or cleaned.lower() in {"default", "ok", "noop"}:
        return []

    tokens = [tok.strip() for tok in cleaned.split(",") if tok.strip()]
    if not tokens:
        return []

    parsed: list[FakeScenarioEvent] = []
    for token in tokens:
        if "=" in token:
            key, raw_val = token.split("=", 1)
            key = key.strip().lower()
            raw_val = raw_val.strip()
        elif ":" in token and not Path(token).is_file():
            key, raw_val = token.split(":", 1)
            key = key.strip().lower()
            raw_val = raw_val.strip()
        else:
            key = token.lower()
            raw_val = None

        if key not in SUPPORTED_DIRECTIVES:
            return None

        arg: Any = raw_val
        if key in {"crash_after", "hang_after", "disconnect_after", "slow_ms"}:
            arg = int(raw_val) if raw_val is not None else 0
        elif raw_val is None:
            arg = True

        parsed.append(FakeScenarioEvent(msg=-1, directive=key, directive_arg=arg))

    return parsed


def _default_scenario_roots() -> list[Path]:
    roots: list[Path] = []
    env_dir = os.environ.get(ENV_FAKE_SCENARIOS_DIR, "").strip()
    if env_dir:
        roots.append(Path(env_dir).expanduser().resolve())

    # Discover tests/fixtures/core_events relative to package root if running from source
    candidate = Path(__file__).resolve().parents[3] / "tests" / "fixtures" / "core_events"
    if candidate.is_dir():
        roots.append(candidate)

    cwd_candidate = Path.cwd() / "tests" / "fixtures" / "core_events"
    if cwd_candidate.is_dir() and cwd_candidate not in roots:
        roots.append(cwd_candidate)

    return roots


class JsonlFakeScenarioLoader:
    """JSONL scenario loader implementing `FakeScenarioLoader` protocol.

    Accepts:
    - Inline directive strings (`"default"`, `"connect_fail"`, `"crash_after=2,slow_ms=10"`)
    - Explicit paths to `.jsonl` files
    - Fixture names relative to `root` (e.g. `"Fight/success"` -> `<root>/Fight/success.jsonl`)
    """

    def __init__(self, root: str | Path | None = None) -> None:
        self._roots: list[Path] = []
        if root is not None:
            self._roots.append(Path(root).expanduser().resolve())
        for fallback in _default_scenario_roots():
            if fallback not in self._roots:
                self._roots.append(fallback)

    def resolve_path(self, scenario: str | Path) -> Path:
        """Resolve a scenario name or path to an existing `.jsonl` file."""
        candidate = Path(scenario).expanduser()
        if candidate.is_file():
            return candidate.resolve()

        rel = str(scenario)
        if not rel.endswith(".jsonl"):
            rel = f"{rel}.jsonl"

        for root in self._roots:
            resolved = root / rel
            if resolved.is_file():
                return resolved.resolve()

        searched = ", ".join(str(r) for r in self._roots) or "(no search roots)"
        raise FileNotFoundError(f"Fake scenario {scenario!r} not found (searched: {searched})")

    def load(self, scenario: str | Path) -> list[FakeScenarioEvent]:
        """Load a scenario name, inline spec, or `.jsonl` file into `FakeScenarioEvent` items."""
        from maacp.worker.backend import FakeScenarioEvent

        if isinstance(scenario, str):
            inline = parse_inline_scenario(scenario)
            if inline is not None:
                return inline

        path = self.resolve_path(scenario)
        events: list[FakeScenarioEvent] = []
        for lineno, raw_line in enumerate(path.read_text(encoding="utf-8").splitlines(), start=1):
            line = raw_line.strip()
            if not line or line.startswith("#"):
                continue
            try:
                obj = json.loads(line)
            except json.JSONDecodeError as exc:
                raise ValueError(f"Invalid JSON in {path}:{lineno}: {exc}") from exc
            if not isinstance(obj, dict):
                raise ValueError(f"Scenario line must be a JSON object in {path}:{lineno}")

            directive = str(obj["directive"]) if obj.get("directive") else None
            if directive is not None and directive.strip().lower() not in SUPPORTED_DIRECTIVES:
                raise ValueError(f"Unsupported directive {directive!r} in {path}:{lineno}")
            raw_details = obj.get("details", {})
            if not isinstance(raw_details, dict):
                raise ValueError(f"Scenario 'details' must be a JSON object in {path}:{lineno}")

            events.append(
                FakeScenarioEvent(
                    msg=int(obj.get("msg", -1)),
                    details=dict(raw_details),
                    delay_ms=int(obj.get("delay_ms", 0)),
                    directive=directive,
                    directive_arg=obj.get("arg"),
                )
            )
        return events


# ---------------------------------------------------------------------------
# AsstMsg JSONL Event Recorder (MAACP_RECORD_EVENTS=1)
# ---------------------------------------------------------------------------


def is_event_recording_enabled(env: Mapping[str, str] | None = None) -> bool:
    """Return True when `MAACP_RECORD_EVENTS` is set to a truthy value."""
    environ = os.environ if env is None else env
    raw = environ.get(ENV_RECORD_EVENTS, "").strip().lower()
    return raw in {"1", "true", "yes", "on"}


class EventRecorder:
    """Thread-safe JSONL recorder for raw `AsstMsg` callback events.

    Output format directly matches `JsonlFakeScenarioLoader`:
        {"msg": 10001, "details": {...}, "delay_ms": 12}
    """

    def __init__(self, output_path: str | Path) -> None:
        self._path = Path(output_path).expanduser().resolve()
        self._path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()
        self._last_ts: float | None = None
        self._file = self._path.open("a", encoding="utf-8")
        self._closed = False

    @property
    def path(self) -> Path:
        return self._path

    def record(self, msg: int, details: dict[str, Any], ts: float) -> None:
        """Append a single `AsstMsg` event line and flush immediately."""
        with self._lock:
            if self._closed:
                return
            delay_ms = (
                0 if self._last_ts is None else max(0, round((ts - self._last_ts) * 1000.0))
            )
            self._last_ts = ts
            entry = {
                "msg": int(msg),
                "details": details,
                "delay_ms": delay_ms,
            }
            self._file.write(json.dumps(entry, ensure_ascii=False, separators=(",", ":")) + "\n")
            self._file.flush()

    def close(self) -> None:
        """Flush and close the underlying JSONL file idempotently."""
        with self._lock:
            if not self._closed:
                self._closed = True
                self._file.flush()
                self._file.close()


def create_event_recorder_from_env(
    instance_id: str = "default",
    *,
    user_dir: str | Path | None = None,
    env: Mapping[str, str] | None = None,
) -> EventRecorder | None:
    """Create an `EventRecorder` if `MAACP_RECORD_EVENTS=1`, otherwise return `None`."""
    environ = os.environ if env is None else env
    if not is_event_recording_enabled(environ):
        return None

    explicit_file = environ.get(ENV_RECORD_EVENTS_FILE, "").strip()
    if explicit_file:
        return EventRecorder(Path(explicit_file))

    explicit_dir = environ.get(ENV_RECORD_EVENTS_DIR, "").strip()
    if explicit_dir:
        return EventRecorder(Path(explicit_dir) / f"{instance_id}.jsonl")

    if user_dir is not None:
        return EventRecorder(Path(user_dir) / "recorded_events.jsonl")

    maacp_home = environ.get("MAACP_HOME", "").strip()
    if maacp_home:
        return EventRecorder(Path(maacp_home) / "logs" / f"recorded-events-{instance_id}.jsonl")

    return EventRecorder(Path.cwd() / f"recorded-events-{instance_id}.jsonl")


__all__ = [
    "ENV_FAKE_SCENARIOS_DIR",
    "ENV_RECORD_EVENTS",
    "ENV_RECORD_EVENTS_DIR",
    "ENV_RECORD_EVENTS_FILE",
    "MINIMAL_PNG_BYTES",
    "PNG_SIGNATURE",
    "SUPPORTED_DIRECTIVES",
    "EventRecorder",
    "JsonlFakeScenarioLoader",
    "ScenarioDirectives",
    "create_event_recorder_from_env",
    "extract_directives",
    "is_event_recording_enabled",
    "make_minimal_png",
    "parse_inline_scenario",
    "parse_png_dimensions",
]
