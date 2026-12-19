# SPDX-License-Identifier: AGPL-3.0-only
"""Cross-platform ADB locator and async subprocess helper.

Strictly aligned with ARCHITECTURE.md §5.1–§5.3 and MCP_SPEC.md §2.1 / §2.5.
"""

from __future__ import annotations

import asyncio
import base64
import contextlib
import logging
import os
import re
import shutil
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal

from maacp.config import Settings
from maacp.errors import ErrorCode, MaacpError
from maacp.paths import Paths
from maacp.util.platform import PlatformInfo, get_platform_info
from maacp.util.proc import subprocess_no_window_kwargs
from maacp.worker.protocol import Size2D

_LOG = logging.getLogger("maacp.instance.adb")

AdbSource = Literal[
    "arg",
    "config",
    "env",
    "maacp_tools",
    "PATH",
    "android_sdk",
    "emulator",
]

ADB_KEYBOARD_IME = "com.android.adbkeyboard/.AdbIME"
MAX_TEXT_CHUNK_LEN = 500
MAX_LOG_OUTPUT_CHARS = 4096
MIN_SWIPE_DURATION_MS = 50
MAX_SWIPE_DURATION_MS = 10_000
MIN_KEYCODE = 0
MAX_KEYCODE = 400

# Canonical key name -> Android keycode mapping (MCP_SPEC.md §2.5)
KEY_NAME_MAP: dict[str, int] = {
    "BACK": 4,
    "HOME": 3,
    "ENTER": 66,
    "ESC": 111,
    "APP_SWITCH": 187,
    "MENU": 82,
    "DEL": 67,
    "TAB": 61,
    "SPACE": 62,
    "POWER": 26,
    "VOLUME_UP": 24,
    "VOLUME_DOWN": 25,
}

KEYCODE_FULL_RE = re.compile(r"^KEYCODE_[A-Z0-9_]+$")

# Characters requiring backslash-escaping for remote `sh` + Android `input text` (ARCHITECTURE §5.2)
ADB_TEXT_ESCAPE_CHARS: frozenset[str] = frozenset(
    r"""\'"()&<>;|*~`$?!#%"""
)

_WM_SIZE_RE = re.compile(r"^(Physical|Override)\s+size:\s*(\d+)x(\d+)\s*$", re.IGNORECASE)
_ADB_VERSION_RE = re.compile(r"Android Debug Bridge version\s+([^\s]+)", re.IGNORECASE)


@dataclass(frozen=True, slots=True)
class AdbLocation:
    """Resolved ADB executable path and discovery source."""

    path: str
    source: AdbSource
    version: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "path": self.path,
            "version": self.version or "unknown",
            "source": self.source,
        }


@dataclass(frozen=True, slots=True)
class AdbExecResult:
    """Result of a single `AdbHelper.exec(...)` subprocess invocation."""

    returncode: int
    stdout: str
    stderr: str
    args: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class AdbDeviceEntry:
    """Parsed entry from `adb devices -l`."""

    address: str
    state: str
    product: str | None = None
    model: str | None = None
    device: str | None = None
    transport_id: str | None = None
    usb: str | None = None


def resolve_keycode(key: str | int) -> str:
    """Validate and normalize an Android key name or numeric keycode (MCP_SPEC §2.5).

    Accepts:
    - Named keys (`BACK`, `HOME`, `ENTER`, `ESC`, `APP_SWITCH`, `MENU`, `DEL`, `TAB`,
      `SPACE`, `POWER`, `VOLUME_UP`, `VOLUME_DOWN`, case-insensitive) -> numeric string
    - Full `KEYCODE_*` constant names (case-insensitive) -> uppercase `KEYCODE_*`
    - Integer keycodes in `0..400` -> numeric string
    """
    if isinstance(key, bool):
        raise MaacpError(
            ErrorCode.SCHEMA_INVALID,
            f"Invalid key value: {key!r}",
            details={"key": key},
        )
    if isinstance(key, int):
        if MIN_KEYCODE <= key <= MAX_KEYCODE:
            return str(key)
        raise MaacpError(
            ErrorCode.SCHEMA_INVALID,
            f"Keycode out of range ({MIN_KEYCODE}..{MAX_KEYCODE}): {key}",
            details={"key": key, "min": MIN_KEYCODE, "max": MAX_KEYCODE},
        )

    raw = key.strip()
    if not raw:
        raise MaacpError(
            ErrorCode.SCHEMA_INVALID,
            "Key must not be empty",
            details={"key": key},
        )

    if raw.isdigit() or (raw.startswith("-") and raw[1:].isdigit()):
        code = int(raw)
        if MIN_KEYCODE <= code <= MAX_KEYCODE:
            return str(code)
        raise MaacpError(
            ErrorCode.SCHEMA_INVALID,
            f"Keycode out of range ({MIN_KEYCODE}..{MAX_KEYCODE}): {code}",
            details={"key": key, "min": MIN_KEYCODE, "max": MAX_KEYCODE},
        )

    upper = raw.upper()
    if upper in KEY_NAME_MAP:
        return str(KEY_NAME_MAP[upper])
    if KEYCODE_FULL_RE.match(upper):
        return upper

    raise MaacpError(
        ErrorCode.SCHEMA_INVALID,
        f"Unsupported key: {key!r}",
        details={
            "key": key,
            "named_keys": sorted(KEY_NAME_MAP),
            "range": f"{MIN_KEYCODE}..{MAX_KEYCODE}",
        },
        hint="支持 BACK/HOME/ENTER/ESC/APP_SWITCH/MENU/DEL/TAB/SPACE/POWER/VOLUME_UP/VOLUME_DOWN、"
        "KEYCODE_* 或 0..400 整数",
    )


def escape_adb_input_text(text: str) -> str:
    """Escape printable ASCII text for `adb shell input text <escaped>` in a single pass.

    Per ARCHITECTURE.md §5.2:
    - Space (` `) -> `%s`
    - Each of `\\ ' " ( ) & < > ; | * ~ $ ` ? ! # %` -> prefixed with `\\`
    Single-pass avoids double-escaping `%` introduced by `%s`.
    """
    out: list[str] = []
    for ch in text:
        if ch == " ":
            out.append("%s")
        elif ch in ADB_TEXT_ESCAPE_CHARS:
            out.append("\\" + ch)
        else:
            out.append(ch)
    return "".join(out)


def is_ascii_text(text: str) -> bool:
    """Return True if all characters in `text` are 7-bit ASCII (codepoint <= 0x7F)."""
    return all(ord(ch) <= 0x7F for ch in text)


def parse_wm_size_output(stdout: str, *, landscape: bool = True) -> Size2D:
    """Parse `adb shell wm size` output, preferring `Override size` over `Physical size`."""
    physical: tuple[int, int] | None = None
    override: tuple[int, int] | None = None

    for raw_line in stdout.splitlines():
        line = raw_line.strip()
        match = _WM_SIZE_RE.match(line)
        if not match:
            continue
        kind = match.group(1).lower()
        w, h = int(match.group(2)), int(match.group(3))
        if w <= 0 or h <= 0:
            continue
        if kind == "override":
            override = (w, h)
        else:
            physical = (w, h)

    chosen = override or physical
    if chosen is None:
        raise MaacpError(
            ErrorCode.ADB_ERROR,
            f"Unable to parse `wm size` output: {stdout[:200]!r}",
            details={"stdout": stdout[:MAX_LOG_OUTPUT_CHARS]},
        )

    w, h = chosen
    if landscape and h > w:
        w, h = h, w
    return Size2D(w=w, h=h)


def parse_adb_devices_output(stdout: str) -> list[AdbDeviceEntry]:
    """Parse `adb devices -l` output into structured entries."""
    entries: list[AdbDeviceEntry] = []
    for raw_line in stdout.splitlines():
        line = raw_line.strip()
        if not line:
            continue
        if line.startswith("*") or line.lower().startswith("list of devices"):
            continue
        parts = line.split()
        if len(parts) < 2:
            continue
        address = parts[0]
        state = parts[1]
        kv: dict[str, str] = {}
        for token in parts[2:]:
            if ":" in token:
                key, value = token.split(":", 1)
                kv[key] = value
        entries.append(
            AdbDeviceEntry(
                address=address,
                state=state,
                product=kv.get("product"),
                model=kv.get("model"),
                device=kv.get("device"),
                transport_id=kv.get("transport_id"),
                usb=kv.get("usb"),
            )
        )
    return entries


def parse_adb_version_output(stdout: str) -> str:
    """Extract version string (e.g. `'1.0.41'`) from `adb version` output."""
    match = _ADB_VERSION_RE.search(stdout)
    if match:
        return match.group(1)
    first_line = stdout.strip().splitlines()[0] if stdout.strip() else ""
    return first_line or "unknown"


def _is_valid_executable_file(path: Path) -> bool:
    """Check whether `path` exists as a regular file (and executable on POSIX)."""
    try:
        if not path.is_file():
            return False
        if os.name == "posix":
            return os.access(path, os.X_OK)
        return True
    except OSError:
        return False


def resolve_bundled_adb_path(
    paths: Paths,
    *,
    platform_info: PlatformInfo | None = None,
) -> Path:
    """Resolve the built-in platform-tools adb binary path under `MAACP_HOME`.

    Supports `Paths.adb_binary()` if present, otherwise falls back to
    `paths.platform_tools_dir / <adb_exe_name>`.
    """
    adb_binary_fn = getattr(paths, "adb_binary", None)
    if callable(adb_binary_fn):
        candidate = adb_binary_fn()
        if isinstance(candidate, Path):
            return candidate
        return Path(str(candidate))
    plat = platform_info or get_platform_info()
    return paths.platform_tools_dir / plat.adb_exe_name


def default_emulator_adb_candidates(
    *,
    platform_info: PlatformInfo | None = None,
) -> list[str]:
    """Return common static emulator-bundled ADB paths for the current OS."""
    plat = platform_info or get_platform_info()
    candidates: list[str] = []
    if plat.is_windows:
        for drive in ("C:", "D:", "E:", "F:"):
            candidates.extend(
                [
                    f"{drive}\\Program Files\\Netease\\MuMuPlayer-12.0\\shell\\adb.exe",
                    f"{drive}\\Program Files\\Netease\\MuMuPlayer-12.0\\nx_main\\adb.exe",
                    f"{drive}\\Program Files\\Netease\\MuMu Player 12\\shell\\adb.exe",
                    f"{drive}\\Program Files\\Netease\\MuMu Player 12\\nx_main\\adb.exe",
                    f"{drive}\\LDPlayer\\LDPlayer9\\adb.exe",
                    f"{drive}\\LDPlayer\\LDPlayer4.0\\adb.exe",
                    f"{drive}\\Program Files\\BlueStacks_nxt\\HD-Adb.exe",
                    f"{drive}\\Program Files (x86)\\Nox\\bin\\nox_adb.exe",
                    f"{drive}\\Program Files\\Microvirt\\MEmu\\adb.exe",
                ]
            )
    elif plat.is_macos:
        candidates.extend(
            [
                "/Applications/MuMuPlayer.app/Contents/MacOS/tools/adb",
                "/Applications/BlueStacks.app/Contents/MacOS/HD-Adb",
                str(Path.home() / "Library" / "Android" / "sdk" / "platform-tools" / "adb"),
            ]
        )
    return candidates


def _adb_not_found_hint(platform_info: PlatformInfo) -> str:
    if platform_info.is_linux and platform_info.arch == "arm64":
        return (
            "Google 未提供 Linux arm64 platform-tools 预编译包，请通过系统包管理器安装 "
            "adb（如 `sudo apt install adb` 或 `sudo pacman -S android-tools`），"
            "或在 config.toml 设置 adb.path / 环境变量 MAACP_ADB。"
        )
    return (
        "请运行 `maacp install --with-adb` 安装内置 platform-tools，"
        "或安装系统 adb 并加入 PATH / 设置 MAACP_ADB。"
    )


def locate_adb(
    *,
    adb_path: str | None = None,
    config_adb_path: str | None = None,
    paths: Paths | None = None,
    env: Mapping[str, str] | None = None,
    emulator_candidates: Sequence[str] = (),
    platform_info: PlatformInfo | None = None,
    which_fn: Callable[[str], str | None] = shutil.which,
    file_check_fn: Callable[[Path], bool] = _is_valid_executable_file,
) -> AdbLocation:
    """Locate an ADB binary using deterministic cross-platform precedence.

    Precedence:
    1. Explicit `adb_path` argument (`source="arg"`)
    2. `config.adb.path` (`source="config"`)
    3. `MAACP_ADB` environment variable (`source="env"`)
    4. Built-in MAACP platform-tools (`Paths.adb_binary()` / `tools/platform-tools`,
       `source="maacp_tools"`)
    5. `PATH` via `shutil.which("adb")` (`source="PATH"`)
    6. `$ANDROID_HOME` / `$ANDROID_SDK_ROOT` `platform-tools` (`source="android_sdk"`)
    7. Emulator-bundled ADB candidates (`source="emulator"`)
    """
    plat = platform_info or get_platform_info()
    environ = os.environ if env is None else env
    exe_name = plat.adb_exe_name

    # 1. Explicit argument
    if adb_path is not None and adb_path.strip():
        candidate = Path(adb_path.strip()).expanduser()
        if file_check_fn(candidate):
            return AdbLocation(path=str(candidate), source="arg")
        resolved = which_fn(adb_path.strip())
        if resolved:
            return AdbLocation(path=resolved, source="arg")
        raise MaacpError(
            ErrorCode.ADB_NOT_FOUND,
            f"Specified adb_path does not exist or is not executable: {adb_path!r}",
            details={"adb_path": adb_path, "source": "arg"},
            hint=_adb_not_found_hint(plat),
        )

    # 2. Config adb.path
    if config_adb_path is not None and config_adb_path.strip():
        candidate = Path(config_adb_path.strip()).expanduser()
        if file_check_fn(candidate):
            return AdbLocation(path=str(candidate), source="config")
        resolved = which_fn(config_adb_path.strip())
        if resolved:
            return AdbLocation(path=resolved, source="config")

    # 3. Environment variable MAACP_ADB
    env_adb = environ.get("MAACP_ADB", "").strip()
    if env_adb:
        candidate = Path(env_adb).expanduser()
        if file_check_fn(candidate):
            return AdbLocation(path=str(candidate), source="env")
        resolved = which_fn(env_adb)
        if resolved:
            return AdbLocation(path=resolved, source="env")

    # 4. Built-in MAACP platform-tools (Paths.adb_binary() / tools/platform-tools/adb)
    resolved_paths = paths or Paths.resolve(env=environ)
    bundled = resolve_bundled_adb_path(resolved_paths, platform_info=plat)
    if file_check_fn(bundled):
        return AdbLocation(path=str(bundled), source="maacp_tools")

    # 5. PATH
    in_path = which_fn(exe_name) or (which_fn("adb") if exe_name != "adb" else None)
    if in_path:
        return AdbLocation(path=in_path, source="PATH")

    # 6. ANDROID_HOME / ANDROID_SDK_ROOT
    for sdk_var in ("ANDROID_HOME", "ANDROID_SDK_ROOT"):
        sdk_root = environ.get(sdk_var, "").strip()
        if not sdk_root:
            continue
        sdk_adb = Path(sdk_root).expanduser() / "platform-tools" / exe_name
        if file_check_fn(sdk_adb):
            return AdbLocation(path=str(sdk_adb), source="android_sdk")

    # 7. Emulator-bundled ADB candidates (dynamic first, then static OS defaults)
    seen: set[str] = set()
    all_emu_candidates = [
        *emulator_candidates,
        *default_emulator_adb_candidates(platform_info=plat),
    ]
    for raw_candidate in all_emu_candidates:
        if not raw_candidate or raw_candidate in seen:
            continue
        seen.add(raw_candidate)
        cand_path = Path(raw_candidate).expanduser()
        if file_check_fn(cand_path):
            return AdbLocation(path=str(cand_path), source="emulator")

    raise MaacpError(
        ErrorCode.ADB_NOT_FOUND,
        "Could not locate an adb executable on this system",
        details={"os": plat.os_name, "arch": plat.arch},
        hint=_adb_not_found_hint(plat),
    )


def _truncate_for_log(text: str, limit: int = MAX_LOG_OUTPUT_CHARS) -> str:
    if len(text) <= limit:
        return text
    return text[:limit] + f"... <truncated {len(text) - limit} chars>"


async def _cleanup_timed_out_process(proc: asyncio.subprocess.Process) -> None:
    """Terminate -> kill -> wait an asyncio subprocess to guarantee zero zombies."""
    if proc.returncode is not None:
        return
    with contextlib.suppress(ProcessLookupError, OSError):
        proc.terminate()
    try:
        await asyncio.wait_for(proc.wait(), timeout=1.0)
        return
    except TimeoutError:
        pass
    with contextlib.suppress(ProcessLookupError, OSError):
        proc.kill()
    with contextlib.suppress(TimeoutError, OSError):
        await asyncio.wait_for(proc.wait(), timeout=2.0)


class AdbHelper:
    """Async wrapper around the ADB CLI for discovery and `device_control` operations."""

    def __init__(
        self,
        *,
        settings: Settings | None = None,
        paths: Paths | None = None,
        adb_path: str | None = None,
        env: Mapping[str, str] | None = None,
        platform_info: PlatformInfo | None = None,
    ) -> None:
        self._settings = settings
        self._paths = paths or (settings.paths if settings is not None else Paths.resolve(env=env))
        self._adb_path = adb_path
        self._env = env
        self._platform = platform_info or get_platform_info()

    def locate(
        self,
        *,
        adb_path: str | None = None,
        emulator_candidates: Sequence[str] = (),
    ) -> AdbLocation:
        """Locate the ADB binary applying full cross-platform precedence."""
        explicit = adb_path if adb_path is not None else self._adb_path
        cfg_path = self._settings.adb.path if self._settings is not None else None
        return locate_adb(
            adb_path=explicit,
            config_adb_path=cfg_path,
            paths=self._paths,
            env=self._env,
            emulator_candidates=emulator_candidates,
            platform_info=self._platform,
        )

    async def exec(
        self,
        args: list[str],
        *,
        timeout_s: float = 10.0,
        adb_path: str | None = None,
        check: bool = True,
    ) -> AdbExecResult:
        """Execute `adb <args...>` asynchronously without invoking a local shell.

        Args:
            args: Mandatory `list[str]` of CLI arguments (never a shell string).
            timeout_s: Subprocess timeout in seconds (default 10s).
            adb_path: Optional explicit ADB path override.
            check: If True, raise `MaacpError(ErrorCode.ADB_ERROR)` on non-zero exit.
        """
        if not isinstance(args, list) or not all(isinstance(a, str) for a in args):
            raise TypeError("AdbHelper.exec() requires `args` to be a list[str]")

        resolved_adb = (
            adb_path
            if (adb_path is not None and adb_path.strip())
            else self.locate().path
        )

        try:
            proc = await asyncio.create_subprocess_exec(
                resolved_adb,
                *args,
                stdin=asyncio.subprocess.DEVNULL,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                **subprocess_no_window_kwargs(),
            )
        except FileNotFoundError as exc:
            raise MaacpError(
                ErrorCode.ADB_NOT_FOUND,
                f"ADB executable not found: {resolved_adb}",
                details={"adb_path": resolved_adb},
                hint=_adb_not_found_hint(self._platform),
            ) from exc
        except OSError as exc:
            raise MaacpError(
                ErrorCode.ADB_ERROR,
                f"Failed to spawn ADB process: {exc}",
                details={"adb_path": resolved_adb, "args": list(args)},
            ) from exc

        try:
            stdout_b, stderr_b = await asyncio.wait_for(proc.communicate(), timeout=timeout_s)
        except TimeoutError as exc:
            await _cleanup_timed_out_process(proc)
            _LOG.warning(
                "ADB command timed out after %.2fs: %s %s",
                timeout_s,
                resolved_adb,
                args,
            )
            raise MaacpError(
                ErrorCode.ADB_ERROR,
                f"ADB command timed out after {timeout_s:.1f}s",
                details={"timeout": True, "timeout_s": timeout_s, "args": list(args)},
                hint="检查设备或模拟器是否响应正常，必要时重启 adb server 或模拟器",
            ) from exc

        stdout = stdout_b.decode("utf-8", errors="replace")
        stderr = stderr_b.decode("utf-8", errors="replace")
        returncode = proc.returncode if proc.returncode is not None else -1

        _LOG.debug(
            "adb rc=%d args=%r stdout=%r stderr=%r",
            returncode,
            args,
            _truncate_for_log(stdout),
            _truncate_for_log(stderr),
        )

        result = AdbExecResult(
            returncode=returncode,
            stdout=stdout,
            stderr=stderr,
            args=tuple(args),
        )
        if check and returncode != 0:
            err_msg = stderr.strip() or stdout.strip() or f"exit code {returncode}"
            raise MaacpError(
                ErrorCode.ADB_ERROR,
                f"ADB command failed (rc={returncode}): {err_msg}",
                details={
                    "returncode": returncode,
                    "args": list(args),
                    "stdout": _truncate_for_log(stdout),
                    "stderr": _truncate_for_log(stderr),
                },
            )
        return result

    async def version(self, *, adb_path: str | None = None, timeout_s: float = 5.0) -> str:
        """Query `adb version` and return the parsed version string."""
        res = await self.exec(["version"], timeout_s=timeout_s, adb_path=adb_path, check=True)
        return parse_adb_version_output(res.stdout)

    async def devices(
        self,
        adb_path: str | None = None,
        *,
        timeout_s: float = 10.0,
    ) -> list[AdbDeviceEntry]:
        """Run `adb devices -l` and return parsed device entries."""
        res = await self.exec(["devices", "-l"], timeout_s=timeout_s, adb_path=adb_path, check=True)
        return parse_adb_devices_output(res.stdout)

    async def wm_size(
        self,
        address: str,
        *,
        landscape: bool = True,
        adb_path: str | None = None,
        timeout_s: float = 10.0,
    ) -> Size2D:
        """Query device screen resolution via `adb -s <address> shell wm size`."""
        res = await self.exec(
            ["-s", address, "shell", "wm", "size"],
            timeout_s=timeout_s,
            adb_path=adb_path,
            check=True,
        )
        return parse_wm_size_output(res.stdout, landscape=landscape)

    async def swipe(
        self,
        address: str,
        x1: int,
        y1: int,
        x2: int,
        y2: int,
        duration_ms: int = 300,
        *,
        adb_path: str | None = None,
    ) -> None:
        """Execute `adb -s <address> shell input swipe <x1> <y1> <x2> <y2> <duration_ms>`."""
        if (
            isinstance(duration_ms, bool)
            or not isinstance(duration_ms, int)
            or not (MIN_SWIPE_DURATION_MS <= duration_ms <= MAX_SWIPE_DURATION_MS)
        ):
            raise MaacpError(
                ErrorCode.SCHEMA_INVALID,
                f"Swipe duration_ms must be in {MIN_SWIPE_DURATION_MS}..{MAX_SWIPE_DURATION_MS}, "
                f"got {duration_ms!r}",
                details={"duration_ms": duration_ms},
            )
        timeout_s = max(10.0, duration_ms / 1000.0 + 5.0)
        await self.exec(
            [
                "-s",
                address,
                "shell",
                "input",
                "swipe",
                str(x1),
                str(y1),
                str(x2),
                str(y2),
                str(duration_ms),
            ],
            timeout_s=timeout_s,
            adb_path=adb_path,
            check=True,
        )

    async def key_event(
        self,
        address: str,
        key: str | int,
        *,
        adb_path: str | None = None,
        timeout_s: float = 10.0,
    ) -> None:
        """Execute `adb -s <address> shell input keyevent <keycode>`."""
        resolved = resolve_keycode(key)
        await self.exec(
            ["-s", address, "shell", "input", "keyevent", resolved],
            timeout_s=timeout_s,
            adb_path=adb_path,
            check=True,
        )

    async def get_default_input_method(
        self,
        address: str,
        *,
        adb_path: str | None = None,
        timeout_s: float = 10.0,
    ) -> str:
        """Read `settings get secure default_input_method` without mutating device IME."""
        res = await self.exec(
            ["-s", address, "shell", "settings", "get", "secure", "default_input_method"],
            timeout_s=timeout_s,
            adb_path=adb_path,
            check=True,
        )
        return res.stdout.strip()

    async def input_text(
        self,
        address: str,
        text: str,
        *,
        adb_path: str | None = None,
        timeout_s: float = 10.0,
    ) -> None:
        """Input text onto the device via `input text` (ASCII) or ADBKeyBoard (non-ASCII).

        - ASCII printable text (+ `\\n`): escapes spaces and shell metacharacters, sends in
          chunks of at most 500 characters; newlines are sent as `KEYCODE_ENTER` (66).
        - Non-ASCII text: checks whether `default_input_method == com.android.adbkeyboard/.AdbIME`.
          If active, broadcasts `ADB_INPUT_B64` with base64-encoded UTF-8.
          If NOT active, raises `MaacpError(ErrorCode.UNSUPPORTED_TEXT)` without ever modifying
          the user's active IME.
        """
        if not text:
            return

        if is_ascii_text(text):
            # Reject non-printable ASCII control chars other than '\n'
            for ch in text:
                code = ord(ch)
                if ch != "\n" and not (0x20 <= code <= 0x7E):
                    raise MaacpError(
                        ErrorCode.UNSUPPORTED_TEXT,
                        f"Unsupported control character U+{code:04X} in ASCII text input",
                        details={"codepoint": code},
                        hint="ASCII 文本输入仅支持可打印字符与换行符 \\n",
                    )

            lines = text.split("\n")
            for idx, line in enumerate(lines):
                if line:
                    for start in range(0, len(line), MAX_TEXT_CHUNK_LEN):
                        chunk = line[start : start + MAX_TEXT_CHUNK_LEN]
                        escaped = escape_adb_input_text(chunk)
                        await self.exec(
                            ["-s", address, "shell", "input", "text", escaped],
                            timeout_s=timeout_s,
                            adb_path=adb_path,
                            check=True,
                        )
                if idx < len(lines) - 1:
                    await self.key_event(
                        address,
                        "ENTER",
                        adb_path=adb_path,
                        timeout_s=timeout_s,
                    )
            return

        # Non-ASCII path: strictly read-only IME check; NEVER switch user's IME
        current_ime = await self.get_default_input_method(
            address,
            adb_path=adb_path,
            timeout_s=timeout_s,
        )
        if current_ime != ADB_KEYBOARD_IME:
            raise MaacpError(
                ErrorCode.UNSUPPORTED_TEXT,
                "Non-ASCII text input requires ADBKeyBoard as the active input method",
                details={
                    "current_ime": current_ime,
                    "required_ime": ADB_KEYBOARD_IME,
                },
                hint=(
                    "未检测到 ADBKeyBoard 输入法。请先在设备安装 ADBKeyBoard 并手动设为当前输入法"
                    "（`com.android.adbkeyboard/.AdbIME`）；"
                    "MAACP 不会自动修改用户设备的输入法设置。"
                ),
            )

        for start in range(0, len(text), MAX_TEXT_CHUNK_LEN):
            chunk = text[start : start + MAX_TEXT_CHUNK_LEN]
            b64_payload = base64.b64encode(chunk.encode("utf-8")).decode("ascii")
            await self.exec(
                [
                    "-s",
                    address,
                    "shell",
                    "am",
                    "broadcast",
                    "-a",
                    "ADB_INPUT_B64",
                    "--es",
                    "msg",
                    b64_payload,
                ],
                timeout_s=timeout_s,
                adb_path=adb_path,
                check=True,
            )


__all__ = [
    "ADB_KEYBOARD_IME",
    "ADB_TEXT_ESCAPE_CHARS",
    "KEYCODE_FULL_RE",
    "KEY_NAME_MAP",
    "MAX_KEYCODE",
    "MAX_LOG_OUTPUT_CHARS",
    "MAX_SWIPE_DURATION_MS",
    "MAX_TEXT_CHUNK_LEN",
    "MIN_KEYCODE",
    "MIN_SWIPE_DURATION_MS",
    "AdbDeviceEntry",
    "AdbExecResult",
    "AdbHelper",
    "AdbLocation",
    "AdbSource",
    "default_emulator_adb_candidates",
    "escape_adb_input_text",
    "is_ascii_text",
    "locate_adb",
    "parse_adb_devices_output",
    "parse_adb_version_output",
    "parse_wm_size_output",
    "resolve_bundled_adb_path",
    "resolve_keycode",
]
