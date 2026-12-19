# SPDX-License-Identifier: AGPL-3.0-only
"""Comprehensive unit tests for W0 foundation contracts and utilities."""

from __future__ import annotations

import asyncio
import json
import multiprocessing
import os
import stat
import subprocess
import sys
from datetime import timedelta
from pathlib import Path
from typing import Any

import pytest
from fastmcp import Client, FastMCP
from fastmcp.exceptions import ToolError

from maacp import LICENSE_SPDX, PROJECT_URL, USER_AGENT, __version__
from maacp.config import Settings
from maacp.daemon.app import build_app
from maacp.daemon.services import Services
from maacp.errors import CliExitCode, ErrorCode, MaacpError, WarningCode, make_warning
from maacp.instance.state import (
    ActiveRunInfo,
    DisconnectReason,
    FrameInfo,
    InstanceInfo,
    InstanceState,
    WorkerInfo,
    derive_instance_id,
    validate_instance_id,
)
from maacp.logging_setup import log_context, redact_text, redact_value, setup_logging
from maacp.mcp.envelope import (
    build_device_control_result,
    error_envelope,
    ok_envelope,
    to_tool_error,
    tool_guard,
)
from maacp.paths import Paths
from maacp.store.blobs import BlobStore, canonical_json_bytes, sha256_hex
from maacp.store.db import Database
from maacp.store.refs import RefStore
from maacp.tasks.base import (
    ALL_TASK_TYPES,
    EventParser,
    PrepareContext,
    SemanticEvent,
    TaskSpec,
)
from maacp.tasks.policy import (
    POLICY_DEVICE_CONTROL,
    POLICY_STONE_GACHA,
    SERVER_INSTRUCTIONS,
    check_custom_policy_warnings,
    check_fight_policy_warnings,
    check_report_warnings,
)
from maacp.util.atomic import atomic_write_json, atomic_write_text
from maacp.util.platform import (
    format_iso_utc,
    get_platform_info,
    normalize_arch,
    normalize_os,
    parse_iso_utc,
    utc_now,
    utc_now_iso,
)
from maacp.util.proc import is_pid_matching, reap_popen, subprocess_no_window_kwargs
from maacp.util.ratelimit import AsyncTokenBucket
from maacp.util.ulid import MonotonicULIDGenerator, is_valid_ulid, new_prefixed_id, new_ulid
from maacp.vendor import vendor_schema_path
from maacp.worker.backend import CoreBackend, EventCallback, FakeScenarioLoader
from maacp.worker.protocol import (
    ClickArgs,
    ConnectArgs,
    ConnectExtras,
    ConnectResult,
    EventFrame,
    HelloResult,
    InitArgs,
    LogArgs,
    RequestFrame,
    ResponseFrame,
    RunArgs,
    RunResult,
    ScreencapArgs,
    ScreencapResult,
    SetInstanceOptionsArgs,
    SetParamsArgs,
    Size2D,
    StatusResult,
    WorkerOp,
    decode_frame,
    encode_frame,
    recv_frame,
    send_frame,
)

REPO_ROOT = Path(__file__).resolve().parents[2]


# ---------------------------------------------------------------------------
# 1. Version, Licensing & Vendor Compliance
# ---------------------------------------------------------------------------


def test_version_and_metadata() -> None:
    assert __version__ == "1.0.0"
    assert PROJECT_URL == "https://github.com/GDNDZZK/MAACP"
    assert LICENSE_SPDX == "AGPL-3.0-only"
    assert USER_AGENT == f"MAACP/{__version__} (+{PROJECT_URL})"


def test_license_notice_and_spdx_headers() -> None:
    license_text = (REPO_ROOT / "LICENSE").read_text(encoding="utf-8")
    assert "GNU AFFERO GENERAL PUBLIC LICENSE" in license_text
    assert "Version 3, 19 November 2007" in license_text

    notice_text = (REPO_ROOT / "NOTICE").read_text(encoding="utf-8")
    assert "AGPL-3.0-only" in notice_text
    assert "MaaAssistantArknights" in notice_text

    py_files = list((REPO_ROOT / "src" / "maacp").rglob("*.py")) + list(
        (REPO_ROOT / "tests").rglob("*.py")
    )
    assert len(py_files) >= 15
    for py_file in py_files:
        first_line = py_file.read_text(encoding="utf-8").splitlines()[0]
        assert first_line == "# SPDX-License-Identifier: AGPL-3.0-only", (
            f"Missing SPDX header in {py_file}"
        )


def test_vendored_maa_schemas_present_and_valid() -> None:
    for name in ("maa-infra.schema.json", "maa_tasks_schema.json"):
        path = vendor_schema_path(name)
        assert path.is_file(), f"Missing vendored schema: {name}"
        parsed = json.loads(path.read_text(encoding="utf-8"))
        assert isinstance(parsed, dict)
        assert "$schema" in parsed

    vendor_notice = (REPO_ROOT / "src" / "maacp" / "vendor" / "NOTICE").read_text(encoding="utf-8")
    assert "v6.23.5" in vendor_notice
    assert "AGPL-3.0-only" in vendor_notice


# ---------------------------------------------------------------------------
# 2. Errors & Warnings
# ---------------------------------------------------------------------------


def test_error_and_warning_code_completeness() -> None:
    expected_errors = {
        "BUSY",
        "NOT_CONNECTED",
        "INSTANCE_NOT_FOUND",
        "RUN_NOT_FOUND",
        "REF_NOT_FOUND",
        "INSTANCE_EXISTS",
        "RUN_NOT_ACTIVE",
        "SCHEMA_INVALID",
        "PARAM_NOT_MUTABLE",
        "TASK_APPEND_FAILED",
        "SET_PARAMS_FAILED",
        "CONNECT_FAILED",
        "CORE_NOT_INSTALLED",
        "CORE_LOAD_FAILED",
        "CORE_CRASHED",
        "ADB_NOT_FOUND",
        "ADB_ERROR",
        "UNSUPPORTED_TEXT",
        "VALIDATION_REJECTED",
        "UPSTREAM_NOT_FOUND",
        "UPSTREAM_BAD_REQUEST",
        "UPSTREAM_ERROR",
        "NETWORK_ERROR",
        "UPDATE_BLOCKED",
        "DATA_DIR_LOCKED",
        "PORT_IN_USE",
        "DAEMON_UNAVAILABLE",
        "DAEMON_SHUTTING_DOWN",
        "AUTH_FAILED",
        "TIMEOUT",
        "INTERNAL",
    }
    assert {e.value for e in ErrorCode} == expected_errors

    expected_warnings = {
        "STONE_USE_REQUESTED",
        "GACHA_REQUESTED",
        "UNKNOWN_PARAM",
        "REPORT_NOT_SUPPORTED",
        "CORE_STALE",
        "MODULE_UNVERIFIED",
        "FILTER_UNSUPPORTED",
        "CORE_INCOMPATIBLE",
        "KEY_TASK_MISSING",
        "FIELD_DROPPED",
        "UNDECLARED_OPERATOR",
        "UNKNOWN_OPERATOR",
        "DRONE_TARGET_EMPTY",
    }
    assert {w.value for w in WarningCode} == expected_warnings
    assert CliExitCode.DATA_DIR_LOCKED == 4
    assert CliExitCode.NETWORK_OR_UPSTREAM == 7


def test_maacp_error_serialization() -> None:
    err = MaacpError(
        ErrorCode.BUSY,
        "instance mumu-16384 is running Fight",
        {"run_id": "run_01JTEST"},
        "调用 run_wait 等待或 run_stop 停止",
    )
    assert err.to_envelope() == {
        "ok": False,
        "error": {
            "code": "BUSY",
            "message": "instance mumu-16384 is running Fight",
            "details": {"run_id": "run_01JTEST"},
            "hint": "调用 run_wait 等待或 run_stop 停止",
        },
    }

    minimal = MaacpError("NOT_CONNECTED", "not connected")
    assert minimal.code is ErrorCode.NOT_CONNECTED
    assert minimal.to_dict() == {"code": "NOT_CONNECTED", "message": "not connected"}
    assert make_warning(WarningCode.CORE_STALE, "stale") == {
        "code": "CORE_STALE",
        "message": "stale",
    }


# ---------------------------------------------------------------------------
# 3. Paths & Settings
# ---------------------------------------------------------------------------


def test_paths_layout_and_env_overrides(tmp_path: Path) -> None:
    home = tmp_path / "home"
    core = tmp_path / "custom_core"
    res = tmp_path / "custom_res"

    paths = Paths.resolve(
        env={
            "MAACP_HOME": str(home),
            "MAACP_CORE_DIR": str(core),
            "MAACP_RESOURCE_DIR": str(res),
        }
    )
    assert paths.home == home.resolve()
    assert paths.explicit_core_dir == core.resolve()
    assert paths.explicit_resource_dir == res.resolve()

    paths.ensure_base_dirs()
    assert paths.config_file == home.resolve() / "config.toml"
    assert paths.server_lock == home.resolve() / "run" / "server.lock"
    assert paths.daemon_json == home.resolve() / "run" / "daemon.json"
    assert paths.token_file == home.resolve() / "run" / "token"
    assert paths.worker_log("mumu-16384") == home.resolve() / "logs" / "worker-mumu-16384.log"
    assert (
        paths.core_asst_log("mumu-16384")
        == home.resolve() / "core-user" / "mumu-16384" / "debug" / "asst.log"
    )
    assert paths.db_file == home.resolve() / "data" / "maacp.sqlite3"
    assert paths.ipc_dir.is_dir()
    assert paths.prts_cache_dir.is_dir()
    assert paths.exports_dir.is_dir()


def test_settings_precedence_and_persistence(tmp_path: Path) -> None:
    home = tmp_path / "cfg_home"
    home.mkdir()
    config_file = home / "config.toml"
    config_file.write_text(
        """
[daemon]
host = "127.0.0.1"
port = 52800
log_level = "WARNING"

[prts.ttl]
query = 600

[mirrorchyan]
cdk = "toml-secret-cdk"
""",
        encoding="utf-8",
    )

    env = {
        "MAACP_DAEMON__PORT": "52801",
        "MAACP_DAEMON__ALLOW_REMOTE": "true",
        "MAACP_DAEMON__ALLOWED_HOSTS": "example.local, 10.0.0.2:52801",
        "MAACP_PRTS__TTL__QUERY": "900",
        "MAACP_MIRRORCHYAN__CDK": "env-secret-cdk",
        "MAACP_CORE_DIR": str(tmp_path / "core_env"),
        "MAACP_ADB": "/usr/local/bin/adb",
    }

    settings = Settings.load(
        data_dir=home,
        env=env,
        cli_overrides={"daemon.port": 52802, "core": {"channel": "beta"}},
    )
    # CLI overrides env overrides toml overrides default
    assert settings.daemon.port == 52802
    assert settings.daemon.log_level == "WARNING"
    assert settings.daemon.allow_remote is True
    assert settings.daemon.allowed_hosts == ["example.local", "10.0.0.2:52801"]
    assert settings.prts.ttl.query == 900
    assert settings.prts.ttl.get == 86400  # default
    assert settings.mirrorchyan.cdk == "env-secret-cdk"
    assert settings.core.channel == "beta"
    assert settings.core.dir == str(tmp_path / "core_env")
    assert settings.adb.path == "/usr/local/bin/adb"

    # Redaction hides CDK
    redacted = settings.to_redacted_dict()
    assert redacted["mirrorchyan"]["cdk"] == "***"

    # Save and reload round-trip
    out_path = settings.save_toml(tmp_path / "saved.toml")
    reloaded = Settings.load(data_dir=home, config_file=out_path, env={})
    assert reloaded.daemon.port == 52802
    assert reloaded.prts.ttl.query == 900
    assert reloaded.get_value("prts.ttl.query") == 900

    updated = reloaded.with_updated_value("screenshot.quality", 95)
    assert updated.screenshot.quality == 95

    with pytest.raises(MaacpError) as exc_info:
        Settings.load(data_dir=home, env={}, cli_overrides={"daemon.port": 999999})
    assert exc_info.value.code is ErrorCode.SCHEMA_INVALID


# ---------------------------------------------------------------------------
# 4. Logging & Secret Redaction
# ---------------------------------------------------------------------------


def test_logging_json_format_and_redaction(tmp_path: Path) -> None:
    log_path = tmp_path / "logs" / "daemon.log"
    logger = setup_logging(log_path, level="DEBUG", logger_name="maacp.test_w0")

    with log_context(instance_id="mumu-16384", run_id="run_01JXYZ"):
        logger.info(
            "Request Authorization: Bearer supersecret12345 url=https://mirrorchyan.com/api?cdk=mycdk999",
            extra={
                "extra_data": {
                    "token": "raw-token-value",
                    "mirrorchyan_cdk": "raw-cdk",
                    "safe": "ok",
                }
            },
        )

    lines = log_path.read_text(encoding="utf-8").splitlines()
    assert len(lines) == 1
    entry = json.loads(lines[0])
    assert entry["level"] == "INFO"
    assert entry["instance_id"] == "mumu-16384"
    assert entry["run_id"] == "run_01JXYZ"
    assert "supersecret12345" not in entry["msg"]
    assert "mycdk999" not in entry["msg"]
    assert entry["token"] == "***"
    assert entry["mirrorchyan_cdk"] == "***"
    assert entry["safe"] == "ok"

    assert "***" in redact_text("Authorization: Bearer abcdef123456")
    assert redact_value({"Authorization": "Bearer secret", "nested": [{"cdk": "k"}]}) == {
        "Authorization": "***",
        "nested": [{"cdk": "***"}],
    }


# ---------------------------------------------------------------------------
# 5. Util Modules
# ---------------------------------------------------------------------------


def test_ulid_monotonicity_and_prefixes() -> None:
    gen = MonotonicULIDGenerator()
    fixed_ms = 1_797_600_000_000
    batch = [gen.generate(timestamp_ms=fixed_ms) for _ in range(200)]
    assert batch == sorted(batch)
    assert len(set(batch)) == 200
    assert all(is_valid_ulid(u) for u in batch)
    assert not is_valid_ulid("too-short")

    uid = new_ulid()
    assert is_valid_ulid(uid)
    for prefix in ("run_", "box_", "depot_", "cop_", "set_", "infra_", "dep"):
        prefixed = new_prefixed_id(prefix)
        expected_prefix = prefix if prefix.endswith("_") else f"{prefix}_"
        assert prefixed.startswith(expected_prefix)
        assert is_valid_ulid(prefixed[len(expected_prefix) :])


def test_atomic_write_and_permissions(tmp_path: Path) -> None:
    secret_file = tmp_path / "run" / "token"
    atomic_write_text(secret_file, "secret-token-value", mode=0o600)
    assert secret_file.read_text(encoding="utf-8") == "secret-token-value"
    if os.name == "posix":
        mode = stat.S_IMODE(secret_file.stat().st_mode)
        assert mode == 0o600

    json_file = tmp_path / "daemon.json"
    atomic_write_json(json_file, {"pid": 123, "ok": True})
    assert json.loads(json_file.read_text(encoding="utf-8")) == {"pid": 123, "ok": True}


def test_proc_and_platform_helpers() -> None:
    assert is_pid_matching(os.getpid()) is True
    assert is_pid_matching(os.getpid(), expected_create_time=1.0) is False
    assert is_pid_matching(-1) is False

    proc = subprocess.Popen([sys.executable, "-c", "pass"])
    rc = reap_popen(proc, timeout_s=5.0)
    assert rc == 0

    kw = subprocess_no_window_kwargs()
    assert isinstance(kw, dict)

    assert normalize_os("Linux") == "linux"
    assert normalize_os("Windows") == "windows"
    assert normalize_os("Darwin") == "macos"
    assert normalize_arch("x86_64") == "x64"
    assert normalize_arch("AMD64") == "x64"
    assert normalize_arch("aarch64") == "arm64"
    assert normalize_arch("arm64") == "arm64"

    pinfo = get_platform_info()
    assert pinfo.maacore_lib_name in {"libMaaCore.so", "MaaCore.dll", "libMaaCore.dylib"}

    now_str = utc_now_iso()
    assert now_str.endswith("Z")
    parsed = parse_iso_utc(now_str)
    assert format_iso_utc(parsed) == now_str


async def test_async_token_bucket_rate_limiting() -> None:
    fake_now = [0.0]
    sleeps: list[float] = []

    def clock() -> float:
        return fake_now[0]

    async def sleeper(delay: float) -> None:
        sleeps.append(delay)
        fake_now[0] += delay

    bucket = AsyncTokenBucket(rate=2.0, capacity=2.0, clock=clock, sleeper=sleeper)
    # Initial burst of 2 succeeds with 0 wait
    assert await bucket.acquire() == 0.0
    assert await bucket.acquire() == 0.0
    # 3rd and 4th require 0.5s each
    w3 = await bucket.acquire()
    w4 = await bucket.acquire()
    assert w3 == pytest.approx(0.5)
    assert w4 == pytest.approx(0.5)
    assert sleeps == pytest.approx([0.5, 0.5])

    async with bucket:
        pass
    assert fake_now[0] == pytest.approx(1.5)


# ---------------------------------------------------------------------------
# 6. Worker Protocol & CoreBackend
# ---------------------------------------------------------------------------


def test_worker_protocol_frames_and_pipe_roundtrip() -> None:
    expected_ops = {
        "hello",
        "init",
        "create",
        "set_instance_options",
        "connect",
        "run",
        "set_params",
        "stop",
        "status",
        "screencap",
        "click",
        "back_to_home",
        "log",
        "destroy",
        "ping",
    }
    assert {op.value for op in WorkerOp} == expected_ops

    # Typed arg/result round-trips
    conn_args = ConnectArgs(
        adb_path="/usr/bin/adb",
        address="127.0.0.1:16384",
        config="General",
        extras=ConnectExtras(name="MuMuEmulator12", json={"index": 0}),
    )
    assert ConnectArgs.from_dict(conn_args.to_dict()) == conn_args

    conn_res = ConnectResult(
        uuid="dev-uuid-1",
        resolution=Size2D(1920, 1080),
        core_frame=Size2D(1280, 720),
        screencap_method="MumuExtras",
        screencap_cost_ms=8,
        touch_mode="maatouch",
    )
    assert ConnectResult.from_dict(conn_res.to_dict()) == conn_res

    # Wire frame encode/decode including binary PNG blob over real multiprocessing.Pipe
    png_stub = b"\x89PNG\r\n\x1a\nFAKEPNGDATA"
    req = RequestFrame(id=17, op=WorkerOp.RUN, args=RunArgs("Fight", {"stage": "1-7"}).to_dict())
    res_ok = ResponseFrame.success(
        19,
        ScreencapResult(format="png", bytes=len(png_stub), width=1280, height=720).to_dict(),
        blob_data=png_stub,
    )
    res_err = ResponseFrame.from_error(
        18, MaacpError(ErrorCode.TASK_APPEND_FAILED, "AsstAppendTask returned 0")
    )
    evt = EventFrame(seq=1024, ts=1797600000.512, msg=20003, details={"what": "StageDrops"})

    parent_conn, child_conn = multiprocessing.Pipe()
    try:
        for frame in (req, res_ok, res_err, evt):
            send_frame(parent_conn, frame)
            received = recv_frame(child_conn)
            assert received == frame
    finally:
        parent_conn.close()
        child_conn.close()

    # Missing binary payload when blob=true raises ValueError
    header_bytes, _ = encode_frame(res_ok)
    with pytest.raises(ValueError, match="blob=true"):
        decode_frame(header_bytes, None)


def test_core_backend_protocol_and_fake_scenario_loader(
    tmp_path: Path,
    fake_scenario_loader: FakeScenarioLoader,
) -> None:
    class DummyBackend:
        def set_event_callback(self, callback: EventCallback) -> None:
            self._cb = callback

        def hello(self) -> HelloResult:
            return HelloResult("v6.23.5", __version__, os.getpid())

        def init(self, args: InitArgs) -> dict[str, Any]:
            return {"ok": True}

        def create(self) -> dict[str, Any]:
            return {"ok": True}

        def set_instance_options(self, args: SetInstanceOptionsArgs) -> dict[str, Any]:
            return {"ok": True}

        def connect(self, args: ConnectArgs) -> ConnectResult:
            return ConnectResult(uuid="uuid-1")

        def run(self, args: RunArgs) -> RunResult:
            return RunResult(task_id=1)

        def set_params(self, args: SetParamsArgs) -> dict[str, Any]:
            return {"ok": True}

        def stop(self) -> dict[str, Any]:
            return {"ok": True}

        def status(self) -> StatusResult:
            return StatusResult(running=False, connected=True, uuid="uuid-1", tasks=[])

        def screencap(self, args: ScreencapArgs) -> tuple[ScreencapResult, bytes]:
            return ScreencapResult(format="png", bytes=4), b"1234"

        def click(self, args: ClickArgs) -> dict[str, Any]:
            return {"ok": True}

        def back_to_home(self) -> dict[str, Any]:
            return {"ok": True}

        def log(self, args: LogArgs) -> dict[str, Any]:
            return {"ok": True}

        def destroy(self) -> dict[str, Any]:
            return {"ok": True}

    assert isinstance(DummyBackend(), CoreBackend)

    scenario_file = tmp_path / "sample.jsonl"
    scenario_file.write_text(
        "# comment line\n"
        '{"msg": 10001, "details": {"taskchain": "Fight", "taskid": 1}, "delay_ms": 5}\n'
        '{"directive": "crash_after", "arg": 2}\n',
        encoding="utf-8",
    )
    events = fake_scenario_loader.load(scenario_file)
    assert len(events) == 2
    assert events[0].msg == 10001
    assert events[0].delay_ms == 5
    assert events[1].directive == "crash_after"
    assert events[1].directive_arg == 2


# ---------------------------------------------------------------------------
# 7. Tasks Policy & TaskSpec Base
# ---------------------------------------------------------------------------


def test_policy_verbatim_and_warnings() -> None:
    expected = (
        "【强制约束】除非用户明确要求，否则严禁使用源石碎石（Fight.stone > 0）"
        "或执行抽卡操作（GachaOnce / GachaTenTimes）。"
    )
    assert POLICY_STONE_GACHA == expected
    assert expected in POLICY_DEVICE_CONTROL
    assert "同样严禁通过点击手动执行碎石或寻访" in POLICY_DEVICE_CONTROL
    assert expected in SERVER_INSTRUCTIONS
    assert PROJECT_URL in SERVER_INSTRUCTIONS
    assert LICENSE_SPDX in SERVER_INSTRUCTIONS

    assert check_fight_policy_warnings({"stone": 0}) == []
    w_stone = check_fight_policy_warnings({"stone": 2})
    assert [w["code"] for w in w_stone] == [WarningCode.STONE_USE_REQUESTED.value]

    assert check_custom_policy_warnings({"task_names": ["Award"]}) == []
    w_gacha = check_custom_policy_warnings({"task_names": ["GachaOnce", "GachaTenTimes"]})
    assert [w["code"] for w in w_gacha] == [WarningCode.GACHA_REQUESTED.value]
    w_gacha_sub = check_custom_policy_warnings({"task_names": ["CustomGachaPull"]})
    assert [w["code"] for w in w_gacha_sub] == [WarningCode.GACHA_REQUESTED.value]

    w_rep = check_report_warnings({"report_to_penguin": True, "report_to_yituliu": False})
    assert [w["code"] for w in w_rep] == [WarningCode.REPORT_NOT_SUPPORTED.value]


def test_task_spec_validation_and_prepare(
    maacp_paths: Paths,
    test_settings: Settings,
    ref_store: RefStore,
) -> None:
    assert len(ALL_TASK_TYPES) == 20
    assert "StrongholdProtocol" in ALL_TASK_TYPES

    class DummyParser(EventParser):
        def feed(self, msg: int, details: dict[str, Any], ts: str) -> list[SemanticEvent]:
            return [SemanticEvent(kind="info", text="ok", data=details, seq=1, ts=ts)]

        def state(self) -> dict[str, Any]:
            return {"count": 1}

    class DummyFightSpec(TaskSpec):
        type = "Fight"
        title = "理智作战"
        long_running = True

        def schema(self) -> dict[str, Any]:
            return {
                "$schema": "https://json-schema.org/draft/2020-12/schema",
                "$id": "maa://schema/task/Fight",
                "type": "object",
                "additionalProperties": True,
                "properties": {
                    "stage": {"type": "string", "runtime_mutable": False},
                    "times": {"type": "integer", "minimum": 1, "runtime_mutable": True},
                    "report_to_penguin": {"type": "boolean", "runtime_mutable": True},
                    "box_ref": {"type": "string", "x-maacp": True, "runtime_mutable": False},
                },
            }

        def new_parser(self) -> EventParser:
            return DummyParser()

        def summarize(self, parser_state: dict[str, Any], common: dict[str, Any]) -> dict[str, Any]:
            return {"runs": parser_state["count"]}

    spec = DummyFightSpec()
    assert spec.runtime_mutable_fields == ["report_to_penguin", "times"]
    assert spec.immutable_fields == ["box_ref", "stage"]
    assert spec.maacp_extensions == ["box_ref"]

    ctx = PrepareContext(
        instance_id="mumu-16384",
        paths=maacp_paths,
        settings=test_settings,
        refs=ref_store,
    )
    prepared = spec.prepare(
        {
            "stage": "1-7",
            "times": 5,
            "box_ref": "box_01J1",
            "report_to_penguin": True,
            "future_core_flag": 42,
        },
        ctx,
    )
    assert "box_ref" not in prepared.core_params
    assert prepared.core_params["future_core_flag"] == 42
    warning_codes = {w["code"] for w in prepared.warnings}
    assert warning_codes == {
        WarningCode.UNKNOWN_PARAM.value,
        WarningCode.REPORT_NOT_SUPPORTED.value,
    }

    with pytest.raises(MaacpError) as exc_info:
        spec.validate({"times": 0})
    assert exc_info.value.code is ErrorCode.SCHEMA_INVALID
    assert exc_info.value.details is not None
    assert exc_info.value.details["errors"][0]["pointer"] == "/times"


# ---------------------------------------------------------------------------
# 8. SQLite Store, BlobStore & RefStore
# ---------------------------------------------------------------------------


def test_store_migrations_wal_and_ref_lifecycle(
    test_db: Database,
    ref_store: RefStore,
    maacp_paths: Paths,
) -> None:
    mode_row = test_db.fetchone("PRAGMA journal_mode;")
    assert mode_row is not None
    assert str(mode_row[0]).lower() == "wal"

    tables = {
        str(r["name"])
        for r in test_db.fetchall("SELECT name FROM sqlite_master WHERE type='table'")
    }
    assert {"schema_migrations", "refs", "runs", "prts_cache"}.issubset(tables)
    # Re-running migrate is idempotent
    assert test_db.migrate() == []

    # Deterministic prts copilot ref
    copilot_payload = {"version": 3, "stage_name": "main_01-07", "actions": [{"type": "Deploy"}]}
    expected_sha = sha256_hex(canonical_json_bytes(copilot_payload))
    cop_rec = ref_store.put_prts_copilot(20304, copilot_payload, meta={"stage": "1-7"})
    assert cop_rec.ref == f"cop_prts_20304_{expected_sha[:8]}"
    loaded_rec, loaded_data = ref_store.get(cop_rec.ref)
    assert loaded_rec.sha256 == expected_sha
    assert loaded_data == copilot_payload

    # Per-device retention pruning for box snapshots
    for idx in range(5):
        ref_store.put(
            "box",
            {"device_uuid": "dev-A", "own_opers": [{"name": f"Op{idx}"}]},
            device_uuid="dev-A",
            keep_per_device=3,
        )
    remaining = ref_store.list(kind="box", device_uuid="dev-A")
    assert len(remaining) == 3

    latest = ref_store.get_latest("box", device_uuid="dev-A")
    assert latest is not None
    assert latest[1]["own_opers"][0]["name"] == "Op4"

    # Pagination via read_slice
    list_rec = ref_store.put("infra", {"items": list(range(10)), "text": "a\nb\nc\nd"})
    page1 = ref_store.read_slice(list_rec.ref, field="items", offset=0, limit=4)
    assert page1["total"] == 10
    assert page1["items"] == [0, 1, 2, 3]
    assert page1["next_offset"] == 4

    text_slice = ref_store.read_slice(list_rec.ref, field="text", offset=1, limit=2)
    assert text_slice["mime"] == "text/plain"
    assert text_slice["text"] == "b\nc"
    assert text_slice["next_offset"] == 3

    # TTL expiration
    short_rec = ref_store.put("set", {"members": [1, 2]}, ttl_s=1)
    expired_count = ref_store.expire(now=utc_now() + timedelta(seconds=10))
    assert expired_count == 1
    assert not Path(short_rec.blob_path).exists()
    with pytest.raises(MaacpError) as exc_info:
        ref_store.get(short_rec.ref)
    assert exc_info.value.code is ErrorCode.REF_NOT_FOUND

    # Delete removes DB row and blob
    assert ref_store.delete(cop_rec.ref) is True
    assert ref_store.delete(cop_rec.ref) is False
    assert not Path(cop_rec.blob_path).exists()

    # BlobStore raw bytes check
    blobs = BlobStore(maacp_paths.blobs_dir)
    raw_path, digest = blobs.write_bytes("misc", "sample_bin", b"hello-bytes", ext=".bin")
    assert blobs.read_bytes(raw_path) == b"hello-bytes"
    assert digest == sha256_hex(b"hello-bytes")
    assert blobs.delete(raw_path) is True


# ---------------------------------------------------------------------------
# 9. Instance State, MCP Envelope & Daemon App Factory
# ---------------------------------------------------------------------------


def test_instance_state_and_id_derivation() -> None:
    assert [s.value for s in InstanceState] == ["Disconnected", "Idle", "Running"]
    assert {r.value for r in DisconnectReason} == {
        "CONNECT_FAILED",
        "DEVICE_DISCONNECTED",
        "RESOLUTION_CHANGED",
        "CORE_CRASHED",
        "USER",
    }

    assert derive_instance_id("127.0.0.1:16384") == "mumu-16384"
    assert derive_instance_id("emulator-5554") == "emulator-5554"
    assert derive_instance_id("127.0.0.1:1717") == "playcover-1717"
    assert validate_instance_id("mumu-16384") == "mumu-16384"

    with pytest.raises(MaacpError) as exc_info:
        validate_instance_id("INVALID ID!")
    assert exc_info.value.code is ErrorCode.SCHEMA_INVALID

    info = InstanceInfo(
        instance_id="mumu-16384",
        address="127.0.0.1:16384",
        state=InstanceState.RUNNING,
        uuid="uuid-abc",
        run=ActiveRunInfo(
            run_id="run_01J1",
            type="Fight",
            started_at="2026-12-19T10:00:00Z",
            elapsed_s=12.5,
        ),
        worker=WorkerInfo(pid=12345, stale=False, restarts=0),
        last_frame=FrameInfo(w=1280, h=720, ts="2026-12-19T10:00:10Z"),
        latest_refs={"box_ref": "box_01J1", "depot_ref": None},
    )
    status_dict = info.to_status_dict()
    assert status_dict["state"] == "Running"
    assert status_dict["run"]["run_id"] == "run_01J1"
    assert status_dict["last_frame"] == {"w": 1280, "h": 720, "ts": "2026-12-19T10:00:10Z"}
    assert status_dict["latest_refs"] == {"box_ref": "box_01J1", "depot_ref": None}


async def test_mcp_envelope_and_device_control_result() -> None:
    assert ok_envelope({"x": 1}, warnings=[make_warning(WarningCode.CORE_STALE, "old")]) == {
        "ok": True,
        "x": 1,
        "warnings": [{"code": "CORE_STALE", "message": "old"}],
    }

    err = MaacpError(ErrorCode.BUSY, "running", {"run_id": "run_1"})
    assert error_envelope(err)["error"]["code"] == "BUSY"

    te = to_tool_error(err)
    assert isinstance(te, ToolError)
    parsed = json.loads(str(te))
    assert parsed == {
        "ok": False,
        "error": {
            "code": "BUSY",
            "message": "running",
            "details": {"run_id": "run_1"},
        },
    }

    internal_te = to_tool_error(RuntimeError("boom"))
    parsed_internal = json.loads(str(internal_te))
    assert parsed_internal["error"]["code"] == "INTERNAL"
    assert parsed_internal["error"]["details"]["trace_id"].startswith("trc_")

    # Test tool_guard and multi-content MaacpToolResult through real FastMCP in-memory client
    app = FastMCP("envelope-test")

    @app.tool
    @tool_guard
    async def guarded_fail() -> dict[str, Any]:
        raise MaacpError(ErrorCode.NOT_CONNECTED, "disconnected")

    @app.tool
    def partial_control() -> Any:
        return build_device_control_result(
            ["✓ click 100 200", '✗ type "中文": UNSUPPORTED_TEXT'],
            {"ok": False, "executed": 1},
            images=[(b"\xff\xd8\xff\xd9", "image/jpeg")],
            is_error=True,
        )

    async with Client(app) as client:
        r1 = await client.call_tool("guarded_fail", {}, raise_on_error=False)
        assert r1.is_error is True
        body = json.loads(getattr(r1.content[0], "text", ""))
        assert body["error"]["code"] == "NOT_CONNECTED"

        r2 = await client.call_tool("partial_control", {}, raise_on_error=False)
        assert r2.is_error is True
        assert len(r2.content) == 3
        assert getattr(r2.content[2], "mimeType", None) == "image/jpeg"


async def test_build_app_daemon_and_standalone(test_settings: Settings) -> None:
    mcp, services = build_app(test_settings, mode="daemon")
    assert isinstance(services, Services)
    assert services.mode == "daemon"
    assert mcp.instructions == SERVER_INSTRUCTIONS
    assert POLICY_STONE_GACHA in (mcp.instructions or "")

    try:
        async with Client(mcp) as client:
            policy_res = await client.read_resource("maa://policy")
            policy_text = getattr(policy_res[0], "text", "")
            assert POLICY_STONE_GACHA in policy_text

            about_res = await client.read_resource("maa://about")
            about_text = getattr(about_res[0], "text", "")
            assert LICENSE_SPDX in about_text
            assert PROJECT_URL in about_text
    finally:
        await services.aclose()

    mcp_standalone, services_standalone = build_app(test_settings, mode="standalone")
    assert services_standalone.mode == "standalone"
    assert mcp_standalone.name == "maacp"
    await services_standalone.aclose()


def test_asyncio_smoke() -> None:
    assert asyncio.run(asyncio.sleep(0, result=True)) is True
