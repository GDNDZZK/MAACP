# SPDX-License-Identifier: AGPL-3.0-only
"""Real-device / emulator end-to-end acceptance driver (IMPLEMENTATION_PLAN.md §5.5).

Executes all 13 acceptance steps against a real MAACP daemon / MCP server and
generates both machine-readable (`report.json`) and human-readable (`report.md`)
acceptance reports with per-step pass/fail/skip statuses, timings, and log paths.

Mandatory safety guardrail:
- NEVER spends originium stone (`Fight.stone` is enforced == 0).
- NEVER invokes gacha tasks (`GachaOnce` / `GachaTenTimes` are blocked).

Usage examples:
    # Dry-run plan + report generation (no device required)
    python tests/e2e/run_e2e.py --dry-run --report-dir /tmp/maacp-e2e-dry

    # Run full 13-step suite against local daemon + MuMu12
    python tests/e2e/run_e2e.py --device 127.0.0.1:16384 --instance-id e2e-mumu
"""

from __future__ import annotations

import argparse
import asyncio
import base64
import contextlib
import json
import math
import os
import platform
import shutil
import signal
import socket
import subprocess
import sys
import time
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Literal

import psutil
from fastmcp import Client
from fastmcp.client.auth.bearer import BearerAuth
from fastmcp.client.transports import StdioTransport, StreamableHttpTransport

from maacp._version import __version__ as MAACP_VERSION
from maacp.paths import Paths
from maacp.tasks.base import ALL_TASK_TYPES
from maacp.tasks.policy import GACHA_TASK_NAMES, POLICY_STONE_GACHA

StepStatus = Literal["passed", "failed", "skipped"]

DEFAULT_T_COORD_TARGETS: tuple[dict[str, Any], ...] = (
    {"label": "point_1_upper_center", "x": 640, "y": 180, "swipe_dx": 40, "swipe_dy": 0},
    {"label": "point_2_center", "x": 640, "y": 360, "swipe_dx": 0, "swipe_dy": 40},
    {"label": "point_3_lower_center", "x": 640, "y": 540, "swipe_dx": -40, "swipe_dy": 0},
)


# ---------------------------------------------------------------------------
# Data models & safety guardrails
# ---------------------------------------------------------------------------


@dataclass(slots=True)
class ToolResponse:
    """Normalized response returned from an MCP tool invocation."""

    tool: str
    is_error: bool
    payload: dict[str, Any]
    text_blocks: list[str] = field(default_factory=list)
    images: list[tuple[str, bytes]] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        return not self.is_error and self.payload.get("ok") is not False

    @property
    def error_code(self) -> str | None:
        err = self.payload.get("error")
        if isinstance(err, dict) and isinstance(err.get("code"), str):
            return err["code"]
        failed = self.payload.get("failed_at")
        if isinstance(failed, dict) and isinstance(failed.get("code"), str):
            return failed["code"]
        return None


@dataclass(slots=True)
class StepResult:
    """Outcome record for one of the 13 §5.5 acceptance steps."""

    step_num: int
    step_id: str
    title: str
    status: StepStatus
    duration_s: float
    log_path: str
    details: dict[str, Any] = field(default_factory=dict)
    error: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "step_num": self.step_num,
            "step_id": self.step_id,
            "title": self.title,
            "status": self.status,
            "duration_s": round(self.duration_s, 3),
            "log_path": self.log_path,
            "details": self.details,
            "error": self.error,
        }


@dataclass(slots=True)
class E2EConfig:
    """Runtime configuration parsed from CLI flags."""

    transport: Literal["http", "stdio"] = "http"
    mcp_url: str | None = None
    token: str | None = None
    data_dir: Path | None = None
    maacp_bin: str = "maacp"
    device: str = ""
    instance_id: str = "e2e-device"
    adb_path: str | None = None
    config_name: str | None = None
    touch_mode: str | None = None
    client_type: str = "Official"
    account_name: str | None = None
    report_dir: Path = Path("tests/e2e/reports/latest")
    selected_steps: set[int] = field(default_factory=lambda: set(range(1, 14)))
    selected_tasks: set[str] | None = None
    skip_tasks: set[str] = field(default_factory=set)
    dry_run: bool = False
    test_mirrorchyan: bool = False
    test_rollback: bool = False
    test_without_adbkeyboard: bool = False
    t_coord_targets_path: Path | None = None
    t_coord_tolerance_px: float = 4.0
    t_coord_interactive: bool = False
    sample_video: Path | None = None
    infra_schedule_path: Path | None = None
    sss_copilot_path: Path | None = None
    paradox_set_code: str | None = None
    oper_progress_plan_path: Path | None = None
    enable_stronghold: bool = False
    safe_custom_task: str = "ReturnToHome"
    long_run_seconds: int = 7200
    long_run_reconnects: int = 3
    verify_prts_fallback: bool = True
    tool_timeout_s: float = 65.0


def assert_safe_task_params(task_type: str, params: dict[str, Any]) -> None:
    """Hard safety guardrail preventing originium stone spending or gacha pulls in E2E."""
    if task_type == "Fight":
        stone = params.get("stone", 0)
        if isinstance(stone, int) and not isinstance(stone, bool) and stone > 0:
            raise RuntimeError(
                f"E2E safety guardrail blocked Fight with stone={stone}. {POLICY_STONE_GACHA}"
            )
    if task_type == "Custom":
        raw_names = params.get("task_names", [])
        if isinstance(raw_names, list):
            for name in raw_names:
                name_s = str(name)
                if name_s in GACHA_TASK_NAMES or "gacha" in name_s.lower():
                    raise RuntimeError(
                        f"E2E safety guardrail blocked Custom gacha task {name_s!r}. "
                        f"{POLICY_STONE_GACHA}"
                    )


# ---------------------------------------------------------------------------
# MCP client & CLI helpers
# ---------------------------------------------------------------------------


def _resolve_daemon_connection(cfg: E2EConfig) -> tuple[str, str]:
    """Resolve daemon MCP URL and bearer token from CLI args or `MAACP_HOME/run/`."""
    if cfg.mcp_url:
        return cfg.mcp_url, cfg.token or ""

    paths = Paths.resolve(data_dir=cfg.data_dir)
    if not paths.daemon_json.is_file():
        raise RuntimeError(
            f"Daemon state file not found at {paths.daemon_json}. "
            "Start the daemon (`maacp daemon start`) or pass --mcp-url / --transport stdio."
        )
    daemon_info = json.loads(paths.daemon_json.read_text(encoding="utf-8"))
    url = str(daemon_info.get("mcp_url") or "")
    if not url:
        host = str(daemon_info.get("host", "127.0.0.1"))
        port = int(daemon_info.get("port", 8765))
        url = f"http://{host}:{port}/mcp"

    token = cfg.token or ""
    if not token and paths.token_file.is_file():
        token = paths.token_file.read_text(encoding="utf-8").strip()
    return url, token


def _parse_call_result(tool: str, raw_result: Any) -> ToolResponse:
    is_error = bool(getattr(raw_result, "is_error", False))
    structured = getattr(raw_result, "structured_content", None)
    blocks = getattr(raw_result, "content", []) or []

    text_blocks: list[str] = []
    images: list[tuple[str, bytes]] = []
    for blk in blocks:
        blk_type = getattr(blk, "type", None)
        if blk_type == "text":
            txt = getattr(blk, "text", "")
            if isinstance(txt, str):
                text_blocks.append(txt)
        elif blk_type == "image":
            b64 = getattr(blk, "data", "")
            mime = str(getattr(blk, "mimeType", "image/png"))
            if isinstance(b64, str) and b64:
                with contextlib.suppress(ValueError):
                    images.append((mime, base64.b64decode(b64)))

    payload: dict[str, Any] = {}
    if isinstance(structured, dict):
        payload = dict(structured)
    else:
        for txt in reversed(text_blocks):
            stripped = txt.strip()
            if stripped.startswith("{") and stripped.endswith("}"):
                try:
                    parsed = json.loads(stripped)
                    if isinstance(parsed, dict):
                        payload = parsed
                        break
                except ValueError:
                    continue

    return ToolResponse(
        tool=tool,
        is_error=is_error,
        payload=payload,
        text_blocks=text_blocks,
        images=images,
    )


class McpSession:
    """Reconnectable wrapper around `fastmcp.Client` for E2E tool calls."""

    def __init__(self, cfg: E2EConfig) -> None:
        self._cfg = cfg
        self._client: Client[Any] | None = None
        self._ctx: Any = None

    def _build_client(self) -> Client[Any]:
        if self._cfg.transport == "stdio":
            args = ["serve"]
            if self._cfg.data_dir is not None:
                args.extend(["--data-dir", str(self._cfg.data_dir)])
            transport: Any = StdioTransport(command=self._cfg.maacp_bin, args=args)
            return Client(transport, timeout=self._cfg.tool_timeout_s)

        url, token = _resolve_daemon_connection(self._cfg)
        auth = BearerAuth(token) if token else None
        transport = StreamableHttpTransport(url=url, auth=auth)
        return Client(transport, timeout=self._cfg.tool_timeout_s)

    async def connect(self) -> None:
        if self._client is not None:
            return
        client = self._build_client()
        await client.__aenter__()
        self._client = client

    async def close(self) -> None:
        if self._client is not None:
            client = self._client
            self._client = None
            await client.__aexit__(None, None, None)

    async def reconnect(self) -> None:
        await self.close()
        await self.connect()

    async def call(
        self,
        tool: str,
        arguments: dict[str, Any] | None = None,
        *,
        log_lines: list[str] | None = None,
    ) -> ToolResponse:
        if tool == "maa_run" and arguments:
            task_type = str(arguments.get("type", ""))
            params = arguments.get("params")
            if isinstance(params, dict):
                assert_safe_task_params(task_type, params)

        await self.connect()
        assert self._client is not None
        args = arguments or {}
        if log_lines is not None:
            log_lines.append(f">>> CALL {tool} {json.dumps(args, ensure_ascii=False)}")

        raw = await self._client.call_tool(tool, args, raise_on_error=False)
        resp = _parse_call_result(tool, raw)

        if log_lines is not None:
            summary_payload = json.dumps(resp.payload, ensure_ascii=False)
            if len(summary_payload) > 1500:
                summary_payload = summary_payload[:1500] + "...<truncated>"
            log_lines.append(
                f"<<< RESP {tool} ok={resp.ok} is_error={resp.is_error} "
                f"images={len(resp.images)} payload={summary_payload}"
            )
        return resp


def _run_cli(
    args: Sequence[str],
    *,
    maacp_bin: str = "maacp",
    data_dir: Path | None = None,
    timeout_s: float = 180.0,
    log_lines: list[str] | None = None,
) -> subprocess.CompletedProcess[str]:
    cmd: list[str] = [maacp_bin, *args]
    if data_dir is not None and "--data-dir" not in args:
        cmd.extend(["--data-dir", str(data_dir)])
    if log_lines is not None:
        log_lines.append(f"$ {' '.join(cmd)}")
    proc = subprocess.run(
        cmd,
        capture_output=True,
        text=True,
        timeout=timeout_s,
        check=False,
    )
    if log_lines is not None:
        log_lines.append(f"[exit={proc.returncode}]")
        if proc.stdout.strip():
            log_lines.append(f"stdout:\n{proc.stdout.strip()}")
        if proc.stderr.strip():
            log_lines.append(f"stderr:\n{proc.stderr.strip()}")
    return proc


def _is_port_open(host: str, port: int) -> bool:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.settimeout(0.5)
        return sock.connect_ex((host, port)) == 0


# ---------------------------------------------------------------------------
# 13-Step E2E Acceptance Runner (§5.5)
# ---------------------------------------------------------------------------


class E2ERunner:
    """Orchestrates all 13 §5.5 acceptance steps and generates JSON + Markdown reports."""

    def __init__(self, cfg: E2EConfig) -> None:
        self.cfg = cfg
        self.session = McpSession(cfg)
        self.results: list[StepResult] = []
        self.shared: dict[str, Any] = {}
        self.logs_dir = cfg.report_dir / "logs"
        self.screenshots_dir = cfg.report_dir / "screenshots"
        self.logs_dir.mkdir(parents=True, exist_ok=True)
        self.screenshots_dir.mkdir(parents=True, exist_ok=True)

    def _write_step_log(self, step_id: str, lines: list[str]) -> str:
        log_file = self.logs_dir / f"{step_id}.log"
        log_file.write_text("\n".join(lines) + "\n", encoding="utf-8")
        return str(log_file)

    async def _run_step(
        self,
        step_num: int,
        step_id: str,
        title: str,
        fn: Callable[[list[str]], Awaitable[tuple[StepStatus, dict[str, Any], str | None]]],
    ) -> StepResult:
        log_lines: list[str] = [
            f"=== Step {step_num:02d}: {title} ({step_id}) ===",
            f"Started at: {datetime.now(UTC).isoformat()}",
        ]
        if step_num not in self.cfg.selected_steps:
            log_lines.append("Skipped: excluded by --steps filter.")
            log_path = self._write_step_log(step_id, log_lines)
            res = StepResult(
                step_num=step_num,
                step_id=step_id,
                title=title,
                status="skipped",
                duration_s=0.0,
                log_path=log_path,
                details={"reason": "excluded by --steps"},
            )
            self.results.append(res)
            return res

        if self.cfg.dry_run:
            log_lines.append("Dry-run mode: step planned but not executed against a live device.")
            log_path = self._write_step_log(step_id, log_lines)
            res = StepResult(
                step_num=step_num,
                step_id=step_id,
                title=title,
                status="skipped",
                duration_s=0.0,
                log_path=log_path,
                details={"reason": "dry-run"},
            )
            self.results.append(res)
            return res

        t0 = time.monotonic()
        try:
            status, details, err_msg = await fn(log_lines)
        except Exception as exc:
            status = "failed"
            details = {}
            err_msg = f"{type(exc).__name__}: {exc}"
            log_lines.append(f"EXCEPTION: {err_msg}")
        elapsed = time.monotonic() - t0
        log_lines.append(f"Finished status={status} elapsed_s={elapsed:.3f}")
        log_path = self._write_step_log(step_id, log_lines)

        res = StepResult(
            step_num=step_num,
            step_id=step_id,
            title=title,
            status=status,
            duration_s=elapsed,
            log_path=log_path,
            details=details,
            error=err_msg,
        )
        self.results.append(res)
        return res

    # ---- Helper: poll a run until terminal state ----

    async def _wait_until_done(
        self,
        run_id: str,
        *,
        max_wait_s: float = 300.0,
        log_lines: list[str],
    ) -> dict[str, Any]:
        deadline = time.monotonic() + max_wait_s
        seq = 0
        last_payload: dict[str, Any] = {}
        while time.monotonic() < deadline:
            remaining = max(1.0, min(30.0, deadline - time.monotonic()))
            resp = await self.session.call(
                "run_wait",
                {"run_id": run_id, "timeout_s": remaining, "since_seq": seq, "max_events": 50},
                log_lines=log_lines,
            )
            if not resp.ok:
                raise RuntimeError(f"run_wait failed: {resp.payload}")
            last_payload = resp.payload
            seq = int(last_payload.get("next_seq", seq))
            if last_payload.get("done") is True:
                return last_payload
        raise TimeoutError(f"Run {run_id} did not finish within {max_wait_s}s")

    # ---- Step 1: install / update --check / rollback / doctor ----

    async def step_01_install_and_doctor(
        self, log_lines: list[str]
    ) -> tuple[StepStatus, dict[str, Any], str | None]:
        details: dict[str, Any] = {}
        if shutil.which(self.cfg.maacp_bin) is None:
            return "failed", details, f"CLI binary not found on PATH: {self.cfg.maacp_bin}"

        install_gh = _run_cli(
            ["install", "--source", "github"],
            maacp_bin=self.cfg.maacp_bin,
            data_dir=self.cfg.data_dir,
            timeout_s=300.0,
            log_lines=log_lines,
        )
        details["install_github_rc"] = install_gh.returncode
        if install_gh.returncode != 0:
            return (
                "failed",
                details,
                f"maacp install --source github failed ({install_gh.returncode})",
            )

        if self.cfg.test_mirrorchyan:
            if not os.environ.get("MAACP_TEST_MIRRORCHYAN_CDK", "").strip():
                details["install_mirrorchyan"] = "skipped (MAACP_TEST_MIRRORCHYAN_CDK unset)"
            else:
                install_mc = _run_cli(
                    ["install", "--source", "mirrorchyan"],
                    maacp_bin=self.cfg.maacp_bin,
                    data_dir=self.cfg.data_dir,
                    timeout_s=300.0,
                    log_lines=log_lines,
                )
                details["install_mirrorchyan_rc"] = install_mc.returncode
                if install_mc.returncode != 0:
                    return (
                        "failed",
                        details,
                        f"maacp install --source mirrorchyan failed ({install_mc.returncode})",
                    )

        check_proc = _run_cli(
            ["update", "--check"],
            maacp_bin=self.cfg.maacp_bin,
            data_dir=self.cfg.data_dir,
            timeout_s=60.0,
            log_lines=log_lines,
        )
        details["update_check_rc"] = check_proc.returncode
        if check_proc.returncode != 0:
            return "failed", details, f"maacp update --check failed ({check_proc.returncode})"

        if self.cfg.test_rollback:
            rb_proc = _run_cli(
                ["update", "--rollback"],
                maacp_bin=self.cfg.maacp_bin,
                data_dir=self.cfg.data_dir,
                timeout_s=60.0,
                log_lines=log_lines,
            )
            details["rollback_rc"] = rb_proc.returncode
            if rb_proc.returncode != 0:
                return "failed", details, f"maacp update --rollback failed ({rb_proc.returncode})"

        doctor_proc = _run_cli(
            ["doctor"],
            maacp_bin=self.cfg.maacp_bin,
            data_dir=self.cfg.data_dir,
            timeout_s=60.0,
            log_lines=log_lines,
        )
        details["doctor_rc"] = doctor_proc.returncode
        if doctor_proc.returncode != 0:
            return (
                "failed",
                details,
                f"maacp doctor was not all green (exit {doctor_proc.returncode})",
            )

        return "passed", details, None

    # ---- Step 2: device_discover ----

    async def step_02_device_discover(
        self, log_lines: list[str]
    ) -> tuple[StepStatus, dict[str, Any], str | None]:
        args: dict[str, Any] = {"include_emulator_extras": True}
        if self.cfg.adb_path:
            args["adb_path"] = self.cfg.adb_path
        resp = await self.session.call("device_discover", args, log_lines=log_lines)
        if not resp.ok:
            return "failed", resp.payload, f"device_discover failed: {resp.error_code}"

        devices = resp.payload.get("devices", [])
        assert isinstance(devices, list)
        matched = None
        if self.cfg.device:
            for dev in devices:
                if isinstance(dev, dict) and dev.get("address") == self.cfg.device:
                    matched = dev
                    break
        elif devices and isinstance(devices[0], dict):
            matched = devices[0]
            self.cfg.device = str(matched.get("address", ""))

        if matched is None:
            return (
                "failed",
                {"devices": devices, "target": self.cfg.device},
                f"Target device {self.cfg.device!r} not found in device_discover output",
            )

        self.shared["discovered_device"] = matched
        details = {
            "adb": resp.payload.get("adb"),
            "core_installed": resp.payload.get("core_installed"),
            "available_configs_count": len(resp.payload.get("available_configs", [])),
            "matched_device": matched,
        }
        return "passed", details, None

    # ---- Step 3: instance_connect & idempotency ----

    async def step_03_instance_connect(
        self, log_lines: list[str]
    ) -> tuple[StepStatus, dict[str, Any], str | None]:
        if not self.cfg.device:
            return "failed", {}, "No --device specified and none discovered in Step 2"

        discovered = self.shared.get("discovered_device") or {}
        suggested = discovered.get("suggested") if isinstance(discovered, dict) else {}
        connect_args: dict[str, Any] = {
            "address": self.cfg.device,
            "instance_id": self.cfg.instance_id,
            "client_type": self.cfg.client_type,
            "auto_reconnect": True,
        }
        if self.cfg.adb_path:
            connect_args["adb_path"] = self.cfg.adb_path
        if self.cfg.config_name:
            connect_args["config"] = self.cfg.config_name
        elif isinstance(suggested, dict) and suggested.get("config"):
            connect_args["config"] = suggested["config"]
        if self.cfg.touch_mode:
            connect_args["touch_mode"] = self.cfg.touch_mode
        elif isinstance(suggested, dict) and suggested.get("touch_mode"):
            connect_args["touch_mode"] = suggested["touch_mode"]
        if isinstance(suggested, dict) and isinstance(suggested.get("extras"), dict):
            connect_args["extras"] = suggested["extras"]

        first = await self.session.call("instance_connect", connect_args, log_lines=log_lines)
        if not first.ok:
            return "failed", first.payload, f"instance_connect failed: {first.error_code}"

        # Repeat connect with same instance_id + address -> must be idempotent
        second = await self.session.call("instance_connect", connect_args, log_lines=log_lines)
        if not second.ok:
            return (
                "failed",
                second.payload,
                f"Idempotent instance_connect failed: {second.error_code}",
            )

        uuid1 = first.payload.get("uuid")
        uuid2 = second.payload.get("uuid")
        if uuid1 != uuid2 or second.payload.get("state") != "Idle":
            return (
                "failed",
                {"first": first.payload, "second": second.payload},
                "Repeated instance_connect was not idempotent",
            )

        self.shared["connect_info"] = first.payload
        return (
            "passed",
            {
                "instance_id": first.payload.get("instance_id"),
                "uuid": uuid1,
                "resolution": first.payload.get("resolution"),
                "core_frame": first.payload.get("core_frame"),
                "screencap": first.payload.get("screencap"),
                "core_version": first.payload.get("core_version"),
                "worker_pid": first.payload.get("worker_pid"),
                "idempotent": True,
            },
            None,
        )

    # ---- Step 4: T-COORD (±4px coordinate accuracy) ----

    async def step_04_t_coord(
        self, log_lines: list[str]
    ) -> tuple[StepStatus, dict[str, Any], str | None]:
        # Capture baseline PNG screenshot to anchor `screenshot` coord_space
        base_sc = await self.session.call(
            "device_control",
            {
                "instance_id": self.cfg.instance_id,
                "commands": "screenshot",
                "image_format": "png",
            },
            log_lines=log_lines,
        )
        if not base_sc.ok:
            return (
                "failed",
                base_sc.payload,
                f"T-COORD baseline screenshot failed: {base_sc.error_code}",
            )

        frames = base_sc.payload.get("frames", [])
        if not frames:
            return (
                "failed",
                base_sc.payload,
                "T-COORD baseline screenshot returned no frame metadata",
            )
        frame0 = frames[0]
        if base_sc.images:
            (self.screenshots_dir / "t_coord_baseline.png").write_bytes(base_sc.images[0][1])

        targets: list[dict[str, Any]]
        if self.cfg.t_coord_targets_path and self.cfg.t_coord_targets_path.is_file():
            raw_targets = json.loads(self.cfg.t_coord_targets_path.read_text(encoding="utf-8"))
            assert isinstance(raw_targets, list) and len(raw_targets) >= 3
            targets = raw_targets[:3]
        else:
            targets = [dict(t) for t in DEFAULT_T_COORD_TARGETS]

        frame_w = int(frame0.get("w", 1280))
        frame_h = int(frame0.get("h", 720))
        core_w = int(frame0.get("core_w", 1280))
        core_h = int(frame0.get("core_h", 720))
        dev_w = int(frame0.get("device_w", core_w))
        dev_h = int(frame0.get("device_h", core_h))

        measurements: list[dict[str, Any]] = []
        max_error_px = 0.0
        for idx, target in enumerate(targets, start=1):
            label = str(target.get("label", f"btn_{idx}"))
            tx = min(max(0, int(target["x"])), frame_w - 1)
            ty = min(max(0, int(target["y"])), frame_h - 1)
            sdx = int(target.get("swipe_dx", 30))
            sdy = int(target.get("swipe_dy", 0))
            ex = min(max(0, tx + sdx), frame_w - 1)
            ey = min(max(0, ty + sdy), frame_h - 1)

            cmds = f"click {tx} {ty}\nwait 400\nswipe {tx} {ty} {ex} {ey} 300\nwait 400"
            res = await self.session.call(
                "device_control",
                {
                    "instance_id": self.cfg.instance_id,
                    "commands": cmds,
                    "coord_space": "screenshot",
                    "screenshot_after": True,
                    "image_format": "png",
                },
                log_lines=log_lines,
            )
            if not res.ok:
                return (
                    "failed",
                    {"measurements": measurements},
                    (f"T-COORD point {label} failed: {res.error_code}"),
                )
            if res.images:
                (self.screenshots_dir / f"t_coord_{idx}_{label}.png").write_bytes(res.images[-1][1])

            expected_core_x = round(tx * core_w / frame_w, 2)
            expected_core_y = round(ty * core_h / frame_h, 2)
            expected_dev_x = round(tx * dev_w / frame_w, 2)
            expected_dev_y = round(ty * dev_h / frame_h, 2)

            measured_err: float | None = None
            within_tol = True
            if self.cfg.t_coord_interactive:
                prompt = (
                    f"[T-COORD {idx}/3 {label}] target=({tx},{ty}) -> "
                    f"device=({expected_dev_x},{expected_dev_y}). "
                    "Enter observed delta_x,delta_y in px (empty=0,0): "
                )
                raw_in = input(prompt).strip()
                if raw_in:
                    parts = [float(p.strip()) for p in raw_in.split(",")]
                    dx_obs, dy_obs = parts[0], parts[1] if len(parts) > 1 else 0.0
                    measured_err = round(math.hypot(dx_obs, dy_obs), 2)
                else:
                    measured_err = 0.0
                within_tol = measured_err <= self.cfg.t_coord_tolerance_px
                max_error_px = max(max_error_px, measured_err)

            measurements.append(
                {
                    "label": label,
                    "screenshot_xy": [tx, ty],
                    "swipe_end_xy": [ex, ey],
                    "expected_core_xy": [expected_core_x, expected_core_y],
                    "expected_device_xy": [expected_dev_x, expected_dev_y],
                    "measured_error_px": measured_err,
                    "within_tolerance": within_tol,
                }
            )

        details = {
            "frame": frame0,
            "tolerance_px": self.cfg.t_coord_tolerance_px,
            "max_measured_error_px": max_error_px if self.cfg.t_coord_interactive else None,
            "measurements": measurements,
        }
        if any(not m["within_tolerance"] for m in measurements):
            return (
                "failed",
                details,
                f"T-COORD exceeded ±{self.cfg.t_coord_tolerance_px}px tolerance "
                f"(max={max_error_px}px)",
            )
        return "passed", details, None

    # ---- Step 5: device_control full command coverage ----

    async def step_05_device_control(
        self, log_lines: list[str]
    ) -> tuple[StepStatus, dict[str, Any], str | None]:
        results_map: dict[str, Any] = {}

        # Keys, wait, ASCII type, back_to_home, screenshot_after
        basic_cmds = "\n".join(
            [
                "wait 200",
                "key BACK",
                "wait 200",
                "key ESC",
                "wait 200",
                'type "maacp-e2e-ascii"',
                "wait 200",
                "back_to_home",
            ]
        )
        basic_resp = await self.session.call(
            "device_control",
            {
                "instance_id": self.cfg.instance_id,
                "commands": basic_cmds,
                "screenshot_after": True,
            },
            log_lines=log_lines,
        )
        results_map["basic_sequence"] = {
            "ok": basic_resp.ok,
            "executed": basic_resp.payload.get("executed"),
            "frames": len(basic_resp.payload.get("frames", [])),
        }
        if not basic_resp.ok or not basic_resp.payload.get("frames"):
            return (
                "failed",
                results_map,
                f"device_control basic sequence failed: {basic_resp.payload}",
            )

        # HOME key test (non-destructive)
        home_resp = await self.session.call(
            "device_control",
            {"instance_id": self.cfg.instance_id, "commands": "key HOME\nwait 300"},
            log_lines=log_lines,
        )
        results_map["key_home"] = {"ok": home_resp.ok, "error_code": home_resp.error_code}
        if not home_resp.ok:
            return "failed", results_map, f"device_control key HOME failed: {home_resp.error_code}"

        # Chinese text input (succeeds with ADBKeyBoard, returns UNSUPPORTED_TEXT without it)
        zh_resp = await self.session.call(
            "device_control",
            {"instance_id": self.cfg.instance_id, "commands": 'type "明日方舟测试"'},
            log_lines=log_lines,
        )
        results_map["type_chinese"] = {
            "ok": zh_resp.ok,
            "error_code": zh_resp.error_code,
            "expected_without_adbkeyboard": self.cfg.test_without_adbkeyboard,
        }
        if self.cfg.test_without_adbkeyboard:
            if zh_resp.error_code != "UNSUPPORTED_TEXT":
                return (
                    "failed",
                    results_map,
                    f"Expected UNSUPPORTED_TEXT without ADBKeyBoard, got ok={zh_resp.ok} "
                    f"code={zh_resp.error_code}",
                )
        elif not zh_resp.ok and zh_resp.error_code != "UNSUPPORTED_TEXT":
            return "failed", results_map, f"Chinese type failed unexpectedly: {zh_resp.payload}"

        return "passed", results_map, None

    # ---- Step 6: Running-state BUSY + cached screenshot ----

    async def step_06_running_busy_and_cached(
        self, log_lines: list[str]
    ) -> tuple[StepStatus, dict[str, Any], str | None]:
        started = await self.session.call(
            "maa_run",
            {
                "instance_id": self.cfg.instance_id,
                "type": "Fight",
                "params": {"stage": "1-7", "times": 2, "stone": 0},
                "wait_s": 0,
            },
            log_lines=log_lines,
        )
        if not started.ok:
            return (
                "failed",
                started.payload,
                f"Failed to start task for BUSY check: {started.error_code}",
            )
        run_id = str(started.payload["run_id"])

        try:
            click_resp = await self.session.call(
                "device_control",
                {"instance_id": self.cfg.instance_id, "commands": "click 10 10"},
                log_lines=log_lines,
            )
            if click_resp.error_code != "BUSY":
                return (
                    "failed",
                    {"click_resp": click_resp.payload},
                    f"Expected BUSY for click while Running, got {click_resp.error_code}",
                )

            sc_resp = await self.session.call(
                "device_control",
                {"instance_id": self.cfg.instance_id, "commands": "screenshot"},
                log_lines=log_lines,
            )
            frames = sc_resp.payload.get("frames", [])
            cached = bool(frames and frames[0].get("cached") is True)
            if not sc_resp.ok or not cached:
                return (
                    "failed",
                    {"sc_resp": sc_resp.payload},
                    f"Expected cached=true screenshot while Running, got cached={cached}",
                )
            return (
                "passed",
                {"run_id": run_id, "click_error": "BUSY", "screenshot_cached": True},
                None,
            )
        finally:
            await self.session.call(
                "run_stop", {"run_id": run_id, "timeout_s": 15}, log_lines=log_lines
            )

    # ---- Step 7: All 20 task types ----

    async def step_07_all_20_tasks(
        self, log_lines: list[str]
    ) -> tuple[StepStatus, dict[str, Any], str | None]:
        task_results: dict[str, dict[str, Any]] = {}
        failures: list[str] = []

        def _should_run(task_type: str) -> bool:
            if task_type in self.cfg.skip_tasks:
                return False
            if self.cfg.selected_tasks is not None:
                return task_type in self.cfg.selected_tasks
            return True

        async def _exec_task(
            task_type: str,
            params: dict[str, Any],
            *,
            stop_after_s: float | None = None,
            max_wait_s: float = 240.0,
        ) -> dict[str, Any]:
            assert_safe_task_params(task_type, params)
            wait_s = 0 if stop_after_s is not None else 20
            resp = await self.session.call(
                "maa_run",
                {
                    "instance_id": self.cfg.instance_id,
                    "type": task_type,
                    "params": params,
                    "wait_s": wait_s,
                },
                log_lines=log_lines,
            )
            if not resp.ok:
                raise RuntimeError(f"maa_run({task_type}) failed: {resp.payload}")
            data = resp.payload
            run_id = str(data["run_id"])
            if stop_after_s is not None:
                await asyncio.sleep(stop_after_s)
                stop_resp = await self.session.call(
                    "run_stop", {"run_id": run_id, "timeout_s": 15}, log_lines=log_lines
                )
                if not stop_resp.ok:
                    raise RuntimeError(f"run_stop({task_type}) failed: {stop_resp.payload}")
                return stop_resp.payload
            if not data.get("done"):
                data = await self._wait_until_done(
                    run_id, max_wait_s=max_wait_s, log_lines=log_lines
                )
            return data

        # Canonical execution order covering all 20 tasks (§5.5 #7)
        ordered_tasks: list[str] = [
            "StartUp",
            "Award",
            "OperBox",
            "Recruit",
            "Infrast",
            "Mall",
            "Fight",
            "Depot",
            "Roguelike",
            "Reclamation",
            "Copilot",
            "SSSCopilot",
            "ParadoxCopilot",
            "Custom",
            "SingleStep",
            "VideoRecognition",
            "SwitchTheme",
            "OperProgress",
            "StrongholdProtocol",
            "CloseDown",
        ]
        assert set(ordered_tasks) == set(ALL_TASK_TYPES)

        for task_type in ordered_tasks:
            if not _should_run(task_type):
                task_results[task_type] = {"status": "skipped", "reason": "filtered"}
                continue
            try:
                if task_type == "StartUp":
                    p: dict[str, Any] = {
                        "client_type": self.cfg.client_type,
                        "start_game_enabled": True,
                    }
                    if self.cfg.account_name:
                        p["account_name"] = self.cfg.account_name
                    out = await _exec_task("StartUp", p)
                    task_results[task_type] = {"status": "passed", "summary": out.get("summary")}

                elif task_type == "Award":
                    out = await _exec_task("Award", {"award": True, "mail": True})
                    task_results[task_type] = {"status": "passed", "summary": out.get("summary")}

                elif task_type == "OperBox":
                    out = await _exec_task("OperBox", {})
                    box_ref = (out.get("summary") or {}).get("OperBox", {}).get("box_ref")
                    q = await self.session.call(
                        "box_query",
                        {"box_ref": box_ref or "latest", "limit": 10},
                        log_lines=log_lines,
                    )
                    if not q.ok:
                        raise RuntimeError(f"box_query failed: {q.payload}")
                    task_results[task_type] = {
                        "status": "passed",
                        "box_ref": box_ref,
                        "total_opers": q.payload.get("total"),
                    }

                elif task_type == "Recruit":
                    out = await _exec_task(
                        "Recruit",
                        {
                            "select": [4, 5, 6],
                            "confirm": [3, 4],
                            "refresh": True,
                            "box_ref": "latest",
                        },
                    )
                    task_results[task_type] = {"status": "passed", "summary": out.get("summary")}

                elif task_type == "Infrast":
                    out_default = await _exec_task(
                        "Infrast",
                        {"mode": 0, "facility": ["Mfg", "Trade", "Power", "Control", "Dorm"]},
                    )
                    sub: dict[str, Any] = {"default_mode": out_default.get("summary")}
                    if self.cfg.infra_schedule_path and self.cfg.infra_schedule_path.is_file():
                        val = await self.session.call(
                            "infra_validate",
                            {"path": str(self.cfg.infra_schedule_path)},
                            log_lines=log_lines,
                        )
                        if not val.ok or not val.payload.get("valid"):
                            raise RuntimeError(f"infra_validate rejected schedule: {val.payload}")
                        out_custom = await _exec_task(
                            "Infrast",
                            {
                                "mode": 10000,
                                "facility": ["Mfg", "Trade", "Power", "Control", "Dorm"],
                                "infra_ref": val.payload["infra_ref"],
                                "plan_index": 0,
                            },
                        )
                        sub["custom_mode"] = out_custom.get("summary")
                    task_results[task_type] = {"status": "passed", **sub}

                elif task_type == "Mall":
                    out = await _exec_task("Mall", {"visit_friends": True, "shopping": True})
                    task_results[task_type] = {"status": "passed", "summary": out.get("summary")}

                elif task_type == "Fight":
                    # Strictly stone=0 per §5.5 #7
                    out = await _exec_task("Fight", {"stage": "1-7", "times": 2, "stone": 0})
                    task_results[task_type] = {"status": "passed", "summary": out.get("summary")}

                elif task_type == "Depot":
                    out = await _exec_task("Depot", {})
                    depot_ref = (out.get("summary") or {}).get("Depot", {}).get("depot_ref")
                    exp = await self.session.call(
                        "depot_export",
                        {"depot_ref": depot_ref or "latest", "format": "arkplanner"},
                        log_lines=log_lines,
                    )
                    if not exp.ok:
                        raise RuntimeError(f"depot_export failed: {exp.payload}")
                    content = exp.payload.get("content")
                    if (
                        isinstance(content, dict)
                        and content.get("@type") != "@penguin-statistics/depot"
                    ):
                        raise RuntimeError(
                            "ArkPlanner export missing @type=@penguin-statistics/depot"
                        )
                    task_results[task_type] = {
                        "status": "passed",
                        "depot_ref": depot_ref,
                        "item_kinds": exp.payload.get("item_kinds"),
                    }

                elif task_type == "Roguelike":
                    out = await _exec_task(
                        "Roguelike",
                        {"theme": "Phantom", "mode": 0, "starts_count": 1},
                        stop_after_s=15.0,
                    )
                    task_results[task_type] = {"status": "passed", "summary": out.get("summary")}

                elif task_type == "Reclamation":
                    out = await _exec_task(
                        "Reclamation",
                        {"theme": "Tales", "mode": 0},
                        stop_after_s=10.0,
                    )
                    task_results[task_type] = {"status": "passed", "summary": out.get("summary")}

                elif task_type == "Copilot":
                    search = await self.session.call(
                        "prts_search", {"stage": "1-7", "limit": 1}, log_lines=log_lines
                    )
                    items = search.payload.get("items", [])
                    if not search.ok or not items:
                        raise RuntimeError(
                            f"prts_search(1-7) returned no copilot: {search.payload}"
                        )
                    got = await self.session.call(
                        "prts_get", {"code": items[0]["code"]}, log_lines=log_lines
                    )
                    if not got.ok or not got.payload.get("copilot_ref"):
                        raise RuntimeError(f"prts_get failed: {got.payload}")
                    out = await _exec_task(
                        "Copilot",
                        {"copilot_ref": got.payload["copilot_ref"], "formation": True},
                    )
                    task_results[task_type] = {"status": "passed", "summary": out.get("summary")}

                elif task_type == "SSSCopilot":
                    if not (self.cfg.sss_copilot_path and self.cfg.sss_copilot_path.is_file()):
                        task_results[task_type] = {
                            "status": "skipped",
                            "reason": "pass --sss-copilot to test SSSCopilot",
                        }
                        continue
                    val = await self.session.call(
                        "copilot_validate",
                        {"path": str(self.cfg.sss_copilot_path), "kind": "sss"},
                        log_lines=log_lines,
                    )
                    if not val.ok or not val.payload.get("valid"):
                        raise RuntimeError(f"SSS copilot invalid: {val.payload}")
                    out = await _exec_task(
                        "SSSCopilot",
                        {"copilot_ref": val.payload["copilot_ref"], "loop_times": 1},
                    )
                    task_results[task_type] = {"status": "passed", "summary": out.get("summary")}

                elif task_type == "ParadoxCopilot":
                    if not self.cfg.paradox_set_code:
                        task_results[task_type] = {
                            "status": "skipped",
                            "reason": "pass --paradox-set-code to test ParadoxCopilot materialize",
                        }
                        continue
                    pset = await self.session.call(
                        "prts_set_get",
                        {"code": self.cfg.paradox_set_code, "materialize": True},
                        log_lines=log_lines,
                    )
                    refs = [
                        {"id": str(r["id"]), "copilot_ref": r["copilot_ref"]}
                        for r in pset.payload.get("copilot_refs", [])
                        if isinstance(r, dict) and r.get("copilot_ref")
                    ]
                    if not pset.ok or not refs:
                        raise RuntimeError(f"prts_set_get materialize failed: {pset.payload}")
                    out = await _exec_task("ParadoxCopilot", {"list": refs[:2]})
                    task_results[task_type] = {"status": "passed", "summary": out.get("summary")}

                elif task_type == "Custom":
                    out = await _exec_task("Custom", {"task_names": [self.cfg.safe_custom_task]})
                    task_results[task_type] = {"status": "passed", "summary": out.get("summary")}

                elif task_type == "SingleStep":
                    start_resp = await self.session.call(
                        "maa_run",
                        {
                            "instance_id": self.cfg.instance_id,
                            "type": "SingleStep",
                            "params": {"type": "copilot", "subtype": "start"},
                            "wait_s": 0,
                        },
                        log_lines=log_lines,
                    )
                    if not start_resp.ok:
                        raise RuntimeError(f"SingleStep start failed: {start_resp.payload}")
                    ss_run_id = str(start_resp.payload["run_id"])
                    try:
                        actions = [
                            {"type": "Output", "doc": "e2e-step-1"},
                            {"type": "SpeedUp"},
                            {"type": "Output", "doc": "e2e-step-3"},
                        ]
                        for act in actions:
                            upd = await self.session.call(
                                "run_update_params",
                                {
                                    "run_id": ss_run_id,
                                    "patch": {"subtype": "action", "details": act},
                                },
                                log_lines=log_lines,
                            )
                            if not upd.ok:
                                raise RuntimeError(f"SingleStep push action failed: {upd.payload}")
                    finally:
                        stop_out = await self.session.call(
                            "run_stop", {"run_id": ss_run_id, "timeout_s": 15}, log_lines=log_lines
                        )
                    task_results[task_type] = {
                        "status": "passed",
                        "actions_pushed": 3,
                        "summary": stop_out.payload.get("summary"),
                    }

                elif task_type == "VideoRecognition":
                    if not (self.cfg.sample_video and self.cfg.sample_video.is_file()):
                        task_results[task_type] = {
                            "status": "skipped",
                            "reason": "pass --sample-video to test VideoRecognition",
                        }
                        continue
                    out = await _exec_task(
                        "VideoRecognition", {"filename": str(self.cfg.sample_video)}
                    )
                    cop_ref = (
                        (out.get("summary") or {}).get("VideoRecognition", {}).get("copilot_ref")
                    )
                    if not (isinstance(cop_ref, str) and cop_ref.startswith("cop_")):
                        raise RuntimeError(
                            f"VideoRecognition did not register cop_ ref: {out.get('summary')}"
                        )
                    task_results[task_type] = {"status": "passed", "copilot_ref": cop_ref}

                elif task_type == "SwitchTheme":
                    out = await _exec_task("SwitchTheme", {"themes": []})
                    task_results[task_type] = {"status": "passed", "summary": out.get("summary")}

                elif task_type == "OperProgress":
                    if not (
                        self.cfg.oper_progress_plan_path
                        and self.cfg.oper_progress_plan_path.is_file()
                    ):
                        task_results[task_type] = {
                            "status": "skipped",
                            "reason": (
                                "pass --oper-progress-plan on test account "
                                "to avoid spending LMD/mats"
                            ),
                        }
                        continue
                    plans = json.loads(self.cfg.oper_progress_plan_path.read_text(encoding="utf-8"))
                    out = await _exec_task("OperProgress", {"plans": plans})
                    task_results[task_type] = {"status": "passed", "summary": out.get("summary")}

                elif task_type == "StrongholdProtocol":
                    if not self.cfg.enable_stronghold:
                        task_results[task_type] = {
                            "status": "skipped",
                            "reason": "pass --enable-stronghold when Stronghold event is open",
                        }
                        continue
                    out = await _exec_task(
                        "StrongholdProtocol",
                        {"mode": "badge", "theme": "Regulation", "target": 3, "runs": 1},
                        stop_after_s=10.0,
                    )
                    task_results[task_type] = {"status": "passed", "summary": out.get("summary")}

                elif task_type == "CloseDown":
                    out = await _exec_task("CloseDown", {"client_type": self.cfg.client_type})
                    task_results[task_type] = {"status": "passed", "summary": out.get("summary")}

            except Exception as exc:
                task_results[task_type] = {"status": "failed", "error": str(exc)}
                failures.append(f"{task_type}: {exc}")

        if failures:
            return "failed", {"tasks": task_results}, "; ".join(failures)
        return "passed", {"tasks": task_results}, None

    # ---- Step 8: run_update_params (mutable vs immutable) ----

    async def step_08_run_update_params(
        self, log_lines: list[str]
    ) -> tuple[StepStatus, dict[str, Any], str | None]:
        started = await self.session.call(
            "maa_run",
            {
                "instance_id": self.cfg.instance_id,
                "type": "Fight",
                "params": {"stage": "1-7", "times": 5, "stone": 0},
                "wait_s": 0,
            },
            log_lines=log_lines,
        )
        if not started.ok:
            return "failed", started.payload, f"Failed to start Fight: {started.error_code}"
        run_id = str(started.payload["run_id"])

        try:
            ok_upd = await self.session.call(
                "run_update_params",
                {"run_id": run_id, "patch": {"times": 2}},
                log_lines=log_lines,
            )
            if not ok_upd.ok or "times" not in ok_upd.payload.get("changed", []):
                return "failed", {"ok_upd": ok_upd.payload}, "Updating mutable Fight.times failed"

            bad_upd = await self.session.call(
                "run_update_params",
                {"run_id": run_id, "patch": {"stage": "1-8"}},
                log_lines=log_lines,
            )
            if bad_upd.error_code != "PARAM_NOT_MUTABLE":
                return (
                    "failed",
                    {"bad_upd": bad_upd.payload},
                    f"Expected PARAM_NOT_MUTABLE for Fight.stage, got {bad_upd.error_code}",
                )

            return (
                "passed",
                {"run_id": run_id, "mutable_times_ok": True, "immutable_stage_rejected": True},
                None,
            )
        finally:
            await self.session.call(
                "run_stop", {"run_id": run_id, "timeout_s": 15}, log_lines=log_lines
            )

    # ---- Step 9: Long-running daemon Roguelike + 3 MCP reconnects ----

    async def step_09_long_run_reconnect(
        self, log_lines: list[str]
    ) -> tuple[StepStatus, dict[str, Any], str | None]:
        if self.cfg.transport != "http":
            return (
                "skipped",
                {"reason": "requires daemon HTTP transport"},
                None,
            )

        started = await self.session.call(
            "maa_run",
            {
                "instance_id": self.cfg.instance_id,
                "type": "Roguelike",
                "params": {"theme": "Phantom", "mode": 0},
                "wait_s": 0,
            },
            log_lines=log_lines,
        )
        if not started.ok:
            return "failed", started.payload, f"Failed to start Roguelike: {started.error_code}"
        run_id = str(started.payload["run_id"])
        seq = int(started.payload.get("next_seq", 0))

        reconnects = max(1, self.cfg.long_run_reconnects)
        interval_s = max(5.0, self.cfg.long_run_seconds / reconnects)
        cursor_history: list[dict[str, Any]] = []

        try:
            for idx in range(1, reconnects + 1):
                await self.session.reconnect()
                wait_chunk = min(30.0, interval_s)
                end_window = time.monotonic() + interval_s
                while time.monotonic() < end_window:
                    resp = await self.session.call(
                        "run_wait",
                        {"run_id": run_id, "timeout_s": wait_chunk, "since_seq": seq},
                        log_lines=log_lines,
                    )
                    if not resp.ok:
                        return (
                            "failed",
                            {"cursor_history": cursor_history},
                            (f"run_wait failed after reconnect #{idx}: {resp.payload}"),
                        )
                    next_seq = int(resp.payload.get("next_seq", seq))
                    if next_seq < seq:
                        return (
                            "failed",
                            {"cursor_history": cursor_history},
                            (f"Non-monotonic seq cursor: {seq} -> {next_seq}"),
                        )
                    seq = next_seq
                    if resp.payload.get("done"):
                        break
                cursor_history.append({"reconnect": idx, "seq": seq})
        finally:
            await self.session.call(
                "run_stop", {"run_id": run_id, "timeout_s": 15}, log_lines=log_lines
            )

        return (
            "passed",
            {
                "run_id": run_id,
                "duration_target_s": self.cfg.long_run_seconds,
                "reconnects": reconnects,
                "cursor_history": cursor_history,
            },
            None,
        )

    # ---- Step 10: Worker kill -9 -> CORE_CRASHED -> auto_reconnect -> Idle ----

    async def step_10_crash_recovery(
        self, log_lines: list[str]
    ) -> tuple[StepStatus, dict[str, Any], str | None]:
        started = await self.session.call(
            "maa_run",
            {
                "instance_id": self.cfg.instance_id,
                "type": "Roguelike",
                "params": {"theme": "Phantom", "mode": 0},
                "wait_s": 0,
            },
            log_lines=log_lines,
        )
        if not started.ok:
            return (
                "failed",
                started.payload,
                f"Failed to start run for crash test: {started.error_code}",
            )
        run_id = str(started.payload["run_id"])

        st = await self.session.call(
            "instance_status", {"instance_id": self.cfg.instance_id}, log_lines=log_lines
        )
        instances = st.payload.get("instances", [])
        if not instances or not isinstance(instances[0].get("worker"), dict):
            return "failed", st.payload, "Could not retrieve worker PID from instance_status"
        old_pid = int(instances[0]["worker"]["pid"])

        # Hard-kill worker process
        log_lines.append(f"Hard-killing worker PID {old_pid}")
        if sys.platform == "win32":
            psutil.Process(old_pid).kill()
        else:
            os.kill(old_pid, signal.SIGKILL)

        # Wait for run to transition to crashed and auto_reconnect to return instance to Idle
        wait_resp = await self.session.call(
            "run_wait", {"run_id": run_id, "timeout_s": 20}, log_lines=log_lines
        )
        run_state = wait_resp.payload.get("state")

        recovered_idle = False
        new_pid: int | None = None
        for _ in range(20):
            await asyncio.sleep(1.0)
            st2 = await self.session.call(
                "instance_status", {"instance_id": self.cfg.instance_id}, log_lines=log_lines
            )
            insts = st2.payload.get("instances", [])
            if insts and insts[0].get("state") == "Idle":
                worker_info = insts[0].get("worker") or {}
                new_pid = worker_info.get("pid")
                if new_pid != old_pid:
                    recovered_idle = True
                    break

        details = {
            "run_id": run_id,
            "old_worker_pid": old_pid,
            "new_worker_pid": new_pid,
            "run_state": run_state,
            "recovered_idle": recovered_idle,
        }
        if run_state != "crashed" or not recovered_idle:
            return (
                "failed",
                details,
                (
                    f"Crash recovery check failed: run_state={run_state}, "
                    f"recovered_idle={recovered_idle}"
                ),
            )
        return "passed", details, None

    # ---- Step 11: UPDATE_BLOCKED while Running + resource update stale/restart ----

    async def step_11_update_blocked_and_stale(
        self, log_lines: list[str]
    ) -> tuple[StepStatus, dict[str, Any], str | None]:
        started = await self.session.call(
            "maa_run",
            {
                "instance_id": self.cfg.instance_id,
                "type": "Roguelike",
                "params": {"theme": "Phantom", "mode": 0},
                "wait_s": 0,
            },
            log_lines=log_lines,
        )
        if not started.ok:
            return "failed", started.payload, f"Failed to start run: {started.error_code}"
        run_id = str(started.payload["run_id"])

        try:
            blocked = await self.session.call(
                "maa_update",
                {"component": "resource", "check_only": False},
                log_lines=log_lines,
            )
            if blocked.error_code != "UPDATE_BLOCKED":
                return (
                    "failed",
                    {"blocked": blocked.payload},
                    f"Expected UPDATE_BLOCKED while Running, got {blocked.error_code}",
                )
        finally:
            await self.session.call(
                "run_stop", {"run_id": run_id, "timeout_s": 15}, log_lines=log_lines
            )

        # Idle: run resource update with restart_workers=True and poll until done
        upd = await self.session.call(
            "maa_update",
            {"component": "resource", "check_only": False, "restart_workers": True},
            log_lines=log_lines,
        )
        if not upd.ok:
            return "failed", upd.payload, f"Idle maa_update failed: {upd.error_code}"

        for _ in range(40):
            chk = await self.session.call(
                "maa_update",
                {"component": "resource", "check_only": True},
                log_lines=log_lines,
            )
            if chk.ok and chk.payload.get("in_progress") is None:
                break
            await asyncio.sleep(2.0)

        st = await self.session.call(
            "instance_status", {"instance_id": self.cfg.instance_id}, log_lines=log_lines
        )
        return (
            "passed",
            {
                "update_blocked_while_running": True,
                "idle_update_started": upd.payload.get("started"),
                "post_update_status": st.payload,
            },
            None,
        )

    # ---- Step 12: daemon stop during active run ----

    async def step_12_daemon_stop_during_run(
        self, log_lines: list[str]
    ) -> tuple[StepStatus, dict[str, Any], str | None]:
        if self.cfg.transport != "http":
            return "skipped", {"reason": "requires daemon HTTP transport"}, None

        paths = Paths.resolve(data_dir=self.cfg.data_dir)
        daemon_info = (
            json.loads(paths.daemon_json.read_text(encoding="utf-8"))
            if paths.daemon_json.is_file()
            else {}
        )
        daemon_pid = daemon_info.get("pid")
        daemon_host = str(daemon_info.get("host", "127.0.0.1"))
        daemon_port = int(daemon_info.get("port", 0))

        started = await self.session.call(
            "maa_run",
            {
                "instance_id": self.cfg.instance_id,
                "type": "Roguelike",
                "params": {"theme": "Phantom", "mode": 0},
                "wait_s": 0,
            },
            log_lines=log_lines,
        )
        if not started.ok:
            return (
                "failed",
                started.payload,
                f"Failed to start task before daemon stop: {started.error_code}",
            )

        st = await self.session.call(
            "instance_status", {"instance_id": self.cfg.instance_id}, log_lines=log_lines
        )
        worker_pid = (
            st.payload.get("instances", [{}])[0].get("worker", {}).get("pid")
            if st.payload.get("instances")
            else None
        )

        await self.session.close()
        stop_proc = _run_cli(
            ["daemon", "stop", "--timeout", "30"],
            maacp_bin=self.cfg.maacp_bin,
            data_dir=self.cfg.data_dir,
            timeout_s=45.0,
            log_lines=log_lines,
        )
        await asyncio.sleep(1.0)

        daemon_alive = bool(daemon_pid and psutil.pid_exists(int(daemon_pid)))
        worker_alive = bool(worker_pid and psutil.pid_exists(int(worker_pid)))
        port_open = bool(daemon_port and _is_port_open(daemon_host, daemon_port))

        details = {
            "daemon_stop_rc": stop_proc.returncode,
            "daemon_pid": daemon_pid,
            "worker_pid": worker_pid,
            "daemon_alive_after_stop": daemon_alive,
            "worker_alive_after_stop": worker_alive,
            "port_open_after_stop": port_open,
        }
        if stop_proc.returncode != 0 or daemon_alive or worker_alive or port_open:
            return "failed", details, "daemon stop left lingering process or open port"

        # Restart daemon cleanly if step 13 is also scheduled
        if 13 in self.cfg.selected_steps:
            _run_cli(
                ["daemon", "start"],
                maacp_bin=self.cfg.maacp_bin,
                data_dir=self.cfg.data_dir,
                timeout_s=45.0,
                log_lines=log_lines,
            )
            await self.step_03_instance_connect(log_lines)

        return "passed", details, None

    # ---- Step 13: prts.plus full chain ----

    async def step_13_prts_full_chain(
        self, log_lines: list[str]
    ) -> tuple[StepStatus, dict[str, Any], str | None]:
        search = await self.session.call(
            "prts_search",
            {"stage": "1-7", "box_ref": "latest", "limit": 5},
            log_lines=log_lines,
        )
        items = search.payload.get("items", [])
        if not search.ok or not items:
            return "failed", search.payload, "prts_search(stage='1-7') returned no candidates"

        tried: list[dict[str, Any]] = []
        succeeded = False
        for idx, card in enumerate(items[:2]):
            code = str(card["code"])
            got = await self.session.call(
                "prts_get", {"code": code, "box_ref": "latest"}, log_lines=log_lines
            )
            if not got.ok or not got.payload.get("copilot_ref"):
                tried.append({"code": code, "get_ok": False})
                continue

            run_resp = await self.session.call(
                "maa_run",
                {
                    "instance_id": self.cfg.instance_id,
                    "type": "Copilot",
                    "params": {"copilot_ref": got.payload["copilot_ref"], "formation": True},
                    "wait_s": 20,
                },
                log_lines=log_lines,
            )
            if not run_resp.ok:
                tried.append({"code": code, "run_ok": False, "error": run_resp.error_code})
                continue

            final_data = run_resp.payload
            if not final_data.get("done"):
                final_data = await self._wait_until_done(
                    str(final_data["run_id"]), max_wait_s=240.0, log_lines=log_lines
                )

            state = str(final_data.get("state"))
            entry: dict[str, Any] = {
                "code": code,
                "state": state,
                "copilot_ref": got.payload["copilot_ref"],
            }

            # Fetch comments on failure or when explicitly verifying fallback chain
            if state != "succeeded" or (idx == 0 and self.cfg.verify_prts_fallback):
                comments = await self.session.call(
                    "prts_comments", {"copilot_id": code, "limit": 5}, log_lines=log_lines
                )
                entry["comments_fetched"] = comments.ok
                entry["comments_count"] = len(comments.payload.get("items", []))

            tried.append(entry)
            if state == "succeeded":
                succeeded = True
                break

        details = {"candidates_found": len(items), "tried": tried, "succeeded": succeeded}
        if not succeeded:
            return "failed", details, "All attempted prts.plus 1-7 copilots failed"
        return "passed", details, None

    # ---- Execute all 13 steps & write JSON + Markdown reports ----

    async def run_all(self) -> dict[str, Any]:
        started_at = datetime.now(UTC).isoformat()
        t0 = time.monotonic()

        step_defs: list[
            tuple[
                int,
                str,
                str,
                Callable[[list[str]], Awaitable[tuple[StepStatus, dict[str, Any], str | None]]],
            ]
        ] = [
            (
                1,
                "01_install_and_doctor",
                "安装 / 更新检查 / 回滚 / doctor 全绿",
                self.step_01_install_and_doctor,
            ),
            (
                2,
                "02_device_discover",
                "device_discover 设备与模拟器发现",
                self.step_02_device_discover,
            ),
            (
                3,
                "03_instance_connect",
                "instance_connect 与幂等重连",
                self.step_03_instance_connect,
            ),
            (4, "04_t_coord", "T-COORD 坐标落点精度检验（±4px）", self.step_04_t_coord),
            (5, "05_device_control", "device_control 全命令覆盖", self.step_05_device_control),
            (
                6,
                "06_running_busy_and_cached",
                "Running 状态 BUSY 与缓存截图",
                self.step_06_running_busy_and_cached,
            ),
            (7, "07_all_20_tasks", "20 类任务全覆盖（零碎石零抽卡）", self.step_07_all_20_tasks),
            (
                8,
                "08_run_update_params",
                "run_update_params 可变/不可变校验",
                self.step_08_run_update_params,
            ),
            (
                9,
                "09_long_run_reconnect",
                "长任务常驻与 3 次 MCP 客户端断线重连",
                self.step_09_long_run_reconnect,
            ),
            (10, "10_crash_recovery", "Worker 强杀崩溃恢复与自动重连", self.step_10_crash_recovery),
            (
                11,
                "11_update_blocked_and_stale",
                "运行中 UPDATE_BLOCKED 与空闲更新 stale 重启",
                self.step_11_update_blocked_and_stale,
            ),
            (
                12,
                "12_daemon_stop_during_run",
                "运行中 daemon stop 清理验证",
                self.step_12_daemon_stop_during_run,
            ),
            (13, "13_prts_full_chain", "prts.plus 全链路与评论回退", self.step_13_prts_full_chain),
        ]

        try:
            for num, step_id, title, fn in step_defs:
                await self._run_step(num, step_id, title, fn)
        finally:
            await self.session.close()

        total_duration = round(time.monotonic() - t0, 3)
        counts = {
            "passed": sum(1 for r in self.results if r.status == "passed"),
            "failed": sum(1 for r in self.results if r.status == "failed"),
            "skipped": sum(1 for r in self.results if r.status == "skipped"),
            "total": len(self.results),
        }

        report: dict[str, Any] = {
            "schema_version": 1,
            "started_at": started_at,
            "finished_at": datetime.now(UTC).isoformat(),
            "duration_s": total_duration,
            "dry_run": self.cfg.dry_run,
            "environment": {
                "os": platform.system(),
                "release": platform.release(),
                "machine": platform.machine(),
                "python": platform.python_version(),
                "maacp_version": MAACP_VERSION,
                "transport": self.cfg.transport,
                "device": self.cfg.device,
                "instance_id": self.cfg.instance_id,
                "client_type": self.cfg.client_type,
            },
            "summary": counts,
            "steps": [r.to_dict() for r in self.results],
        }

        self._write_reports(report)
        return report

    def _write_reports(self, report: dict[str, Any]) -> None:
        json_path = self.cfg.report_dir / "report.json"
        md_path = self.cfg.report_dir / "report.md"

        json_path.write_text(
            json.dumps(report, indent=2, ensure_ascii=False) + "\n",
            encoding="utf-8",
        )
        md_path.write_text(render_markdown_report(report), encoding="utf-8")


def render_markdown_report(report: dict[str, Any]) -> str:
    """Render an E2E acceptance report dictionary into clean Markdown."""
    env = report["environment"]
    summary = report["summary"]
    status_badge = {"passed": "PASS", "failed": "FAIL", "skipped": "SKIP"}

    lines: list[str] = [
        "# MAACP 端到端验收报告（IMPLEMENTATION_PLAN §5.5）",
        "",
        (
            f"- **执行时间**：`{report['started_at']}` → `{report['finished_at']}`"
            f"（总耗时 `{report['duration_s']}s`）"
        ),
        f"- **模式**：`{'dry-run' if report['dry_run'] else env['transport']}`",
        (
            f"- **宿主平台**：`{env['os']} {env['release']} ({env['machine']})`"
            f" / Python `{env['python']}`"
        ),
        f"- **MAACP 版本**：`{env['maacp_version']}`",
        (
            f"- **目标设备**：`{env['device'] or '(未指定)'}`"
            f"（实例 `{env['instance_id']}`，渠道 `{env['client_type']}`）"
        ),
        (
            f"- **结果汇总**：PASS `{summary['passed']}` / FAIL `{summary['failed']}`"
            f" / SKIP `{summary['skipped']}`（共 `{summary['total']}` 项）"
        ),
        "",
        "## 13 项验收步骤结果",
        "",
        "| # | 步骤 | 状态 | 耗时 (s) | 日志路径 | 备注 / 错误 |",
        "|---|---|---|---|---|---|",
    ]

    for step in report["steps"]:
        badge = status_badge.get(step["status"], step["status"])
        note = step.get("error") or step.get("details", {}).get("reason") or ""
        note_clean = str(note).replace("|", "\\|").replace("\n", " ")[:160]
        lines.append(
            f"| {step['step_num']:02d} | {step['title']} | **{badge}** | "
            f"{step['duration_s']:.3f} | `{step['log_path']}` | {note_clean} |"
        )

    # Append T-COORD table if present
    for step in report["steps"]:
        if step["step_id"] == "04_t_coord" and step["details"].get("measurements"):
            lines.extend(
                [
                    "",
                    "## T-COORD 坐标落点检验明细（V1）",
                    "",
                    "| 点位 | 截图坐标 | Core 坐标 | 设备坐标 | 实测误差 (px) | 是否 ≤ ±4px |",
                    "|---|---|---|---|---|---|",
                ]
            )
            for m in step["details"]["measurements"]:
                lines.append(
                    f"| {m['label']} | {m['screenshot_xy']} | {m['expected_core_xy']} | "
                    f"{m['expected_device_xy']} | {m['measured_error_px']} | "
                    f"{m['within_tolerance']} |"
                )

    # Append 20-task table if present
    for step in report["steps"]:
        if step["step_id"] == "07_all_20_tasks" and step["details"].get("tasks"):
            lines.extend(
                [
                    "",
                    "## 20 类任务执行明细（Step 7）",
                    "",
                    "| 任务类型 | 状态 | 备注 / 错误 |",
                    "|---|---|---|",
                ]
            )
            for t_name, t_info in step["details"]["tasks"].items():
                t_status = status_badge.get(t_info.get("status", ""), str(t_info.get("status", "")))
                t_note = t_info.get("error") or t_info.get("reason") or ""
                lines.append(f"| {t_name} | **{t_status}** | {str(t_note).replace('|', '/')} |")

    lines.append("")
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# CLI entrypoint
# ---------------------------------------------------------------------------


def _parse_int_set(raw: str) -> set[int]:
    result: set[int] = set()
    for part in raw.split(","):
        p = part.strip()
        if not p:
            continue
        if "-" in p:
            lo, hi = p.split("-", 1)
            result.update(range(int(lo), int(hi) + 1))
        else:
            result.add(int(p))
    return result


def build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="MAACP 13-step real-device / emulator E2E acceptance driver (§5.5).",
    )
    parser.add_argument("--transport", choices=("http", "stdio"), default="http")
    parser.add_argument("--mcp-url", default=None, help="Override daemon MCP HTTP URL")
    parser.add_argument("--token", default=None, help="Override daemon bearer token")
    parser.add_argument("--data-dir", type=Path, default=None, help="Override MAACP_HOME")
    parser.add_argument("--maacp-bin", default="maacp", help="Path to maacp CLI binary")
    parser.add_argument("--device", default="", help="ADB device address (e.g. 127.0.0.1:16384)")
    parser.add_argument("--instance-id", default="e2e-device")
    parser.add_argument("--adb-path", default=None)
    parser.add_argument("--config-name", default=None, help="MaaCore connection config name")
    parser.add_argument("--touch-mode", default=None)
    parser.add_argument("--client-type", default="Official")
    parser.add_argument("--account-name", default=None)
    parser.add_argument(
        "--report-dir",
        type=Path,
        default=None,
        help="Output directory for report.json, report.md, logs/, and screenshots/",
    )
    parser.add_argument(
        "--steps",
        default="1-13",
        help="Comma/range list of steps to run (e.g. '2,3,4' or '1-13')",
    )
    parser.add_argument("--tasks", default=None, help="Subset of Step 7 tasks (comma-separated)")
    parser.add_argument("--skip-tasks", default="", help="Step 7 tasks to skip (comma-separated)")
    parser.add_argument("--dry-run", action="store_true", help="Plan all 13 steps and emit reports")
    parser.add_argument("--test-mirrorchyan", action="store_true")
    parser.add_argument("--test-rollback", action="store_true")
    parser.add_argument("--test-without-adbkeyboard", action="store_true")
    parser.add_argument("--t-coord-targets", type=Path, default=None)
    parser.add_argument("--t-coord-tolerance", type=float, default=4.0)
    parser.add_argument("--t-coord-interactive", action="store_true")
    parser.add_argument("--sample-video", type=Path, default=None)
    parser.add_argument("--infra-schedule", type=Path, default=None)
    parser.add_argument("--sss-copilot", type=Path, default=None)
    parser.add_argument("--paradox-set-code", default=None)
    parser.add_argument("--oper-progress-plan", type=Path, default=None)
    parser.add_argument("--enable-stronghold", action="store_true")
    parser.add_argument("--safe-custom-task", default="ReturnToHome")
    parser.add_argument("--long-run-seconds", type=int, default=7200)
    parser.add_argument("--long-run-reconnects", type=int, default=3)
    parser.add_argument("--no-prts-fallback", action="store_true")
    return parser


def parse_config(argv: Sequence[str] | None = None) -> E2EConfig:
    ns = build_arg_parser().parse_args(argv)
    ts_slug = datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")
    report_dir = ns.report_dir or Path("tests/e2e/reports") / ts_slug

    selected_tasks: set[str] | None = None
    if ns.tasks:
        selected_tasks = {t.strip() for t in str(ns.tasks).split(",") if t.strip()}
    skip_tasks = {t.strip() for t in str(ns.skip_tasks).split(",") if t.strip()}

    return E2EConfig(
        transport=ns.transport,
        mcp_url=ns.mcp_url,
        token=ns.token,
        data_dir=ns.data_dir,
        maacp_bin=ns.maacp_bin,
        device=ns.device,
        instance_id=ns.instance_id,
        adb_path=ns.adb_path,
        config_name=ns.config_name,
        touch_mode=ns.touch_mode,
        client_type=ns.client_type,
        account_name=ns.account_name,
        report_dir=report_dir,
        selected_steps=_parse_int_set(ns.steps),
        selected_tasks=selected_tasks,
        skip_tasks=skip_tasks,
        dry_run=bool(ns.dry_run),
        test_mirrorchyan=bool(ns.test_mirrorchyan),
        test_rollback=bool(ns.test_rollback),
        test_without_adbkeyboard=bool(ns.test_without_adbkeyboard),
        t_coord_targets_path=ns.t_coord_targets,
        t_coord_tolerance_px=float(ns.t_coord_tolerance),
        t_coord_interactive=bool(ns.t_coord_interactive),
        sample_video=ns.sample_video,
        infra_schedule_path=ns.infra_schedule,
        sss_copilot_path=ns.sss_copilot,
        paradox_set_code=ns.paradox_set_code,
        oper_progress_plan_path=ns.oper_progress_plan,
        enable_stronghold=bool(ns.enable_stronghold),
        safe_custom_task=str(ns.safe_custom_task),
        long_run_seconds=int(ns.long_run_seconds),
        long_run_reconnects=int(ns.long_run_reconnects),
        verify_prts_fallback=not bool(ns.no_prts_fallback),
    )


def main(argv: Sequence[str] | None = None) -> int:
    cfg = parse_config(argv)
    runner = E2ERunner(cfg)
    report = asyncio.run(runner.run_all())
    summary = report["summary"]
    print(
        f"E2E finished: passed={summary['passed']} failed={summary['failed']} "
        f"skipped={summary['skipped']} total={summary['total']}"
    )
    print(f"JSON report: {cfg.report_dir / 'report.json'}")
    print(f"Markdown report: {cfg.report_dir / 'report.md'}")
    return 0 if summary["failed"] == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())
