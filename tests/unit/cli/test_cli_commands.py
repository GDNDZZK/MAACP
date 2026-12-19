# SPDX-License-Identifier: AGPL-3.0-only
"""Unit tests for MAACP CLI commands (`main`, `config`, `skills`, `doctor`, `logs`, `serve`)."""

from __future__ import annotations

import json
import threading
import time
from pathlib import Path

import pytest
from click.testing import CliRunner

from maacp._version import LICENSE_SPDX, PROJECT_URL, __version__
from maacp.cli import daemon_cmd, serve_cmd
from maacp.cli.daemon_cmd import follow_log_file, tail_log_lines
from maacp.cli.main import main as root_cli
from maacp.config import Settings
from maacp.errors import CliExitCode, ErrorCode, MaacpError
from maacp.paths import Paths


def test_root_cli_version_and_subcommands() -> None:
    runner = CliRunner()
    res_ver = runner.invoke(root_cli, ["--version"])
    assert res_ver.exit_code == 0
    assert __version__ in res_ver.output
    assert LICENSE_SPDX in res_ver.output
    assert PROJECT_URL in res_ver.output

    res_help = runner.invoke(root_cli, ["--help"])
    for cmd_name in ("daemon", "serve", "install", "update", "doctor", "config", "skills"):
        assert cmd_name in res_help.output


def test_config_cli_path_show_get_set_redaction(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    data_dir = tmp_path / "home"
    monkeypatch.setenv("MAACP_MIRRORCHYAN__CDK", "super-secret-cdk-999")
    runner = CliRunner()

    # path
    r_path = runner.invoke(
        root_cli, ["config", "path", "--data-dir", str(data_dir), "--json"]
    )
    assert r_path.exit_code == 0
    p_info = json.loads(r_path.output)
    assert Path(p_info["path"]) == data_dir / "config.toml"
    assert p_info["exists"] is False

    # show redacts mirrorchyan.cdk
    r_show = runner.invoke(
        root_cli, ["config", "show", "--data-dir", str(data_dir), "--json"]
    )
    assert r_show.exit_code == 0
    assert "super-secret-cdk-999" not in r_show.output
    show_data = json.loads(r_show.output)
    assert show_data["mirrorchyan"]["cdk"] == "***"

    # get redacts sensitive key unless --raw
    r_get = runner.invoke(
        root_cli, ["config", "get", "mirrorchyan.cdk", "--data-dir", str(data_dir)]
    )
    assert r_get.exit_code == 0
    assert r_get.output.strip() == "***"

    r_get_raw = runner.invoke(
        root_cli,
        ["config", "get", "mirrorchyan.cdk", "--raw", "--data-dir", str(data_dir)],
    )
    assert r_get_raw.exit_code == 0
    assert r_get_raw.output.strip() == "super-secret-cdk-999"

    # set updates daemon.port WITHOUT writing transient env CDK into config.toml
    r_set = runner.invoke(
        root_cli,
        ["config", "set", "daemon.port", "52888", "--data-dir", str(data_dir), "--json"],
    )
    assert r_set.exit_code == 0, r_set.output
    assert json.loads(r_set.output)["value"] == 52888
    saved_text = (data_dir / "config.toml").read_text(encoding="utf-8")
    assert "52888" in saved_text
    assert "super-secret-cdk-999" not in saved_text

    # Unknown key -> exit code 2
    r_bad = runner.invoke(
        root_cli, ["config", "get", "nonexistent.key", "--data-dir", str(data_dir)]
    )
    assert r_bad.exit_code == int(CliExitCode.USAGE)


def test_skills_export_all_13_skills_and_overwrite(tmp_path: Path) -> None:
    runner = CliRunner()
    dest = tmp_path / "exported_skills"

    r1 = runner.invoke(root_cli, ["skills", "export", str(dest), "--json"])
    assert r1.exit_code == 0, r1.output
    payload = json.loads(r1.output)
    assert payload["count"] == 13
    assert len(payload["skills"]) == 13
    assert "maacp-daemon-ops" in payload["skills"]
    assert "maacp-policy" in payload["skills"]
    for name in payload["skills"]:
        assert (dest / name / "SKILL.md").is_file()
    # References/examples copied too
    assert (dest / "maacp-fight-planning" / "references" / "stage-rules.md").is_file()
    assert (dest / "maacp-daily-routine" / "examples" / "daily-standard.json").is_file()

    # Without --overwrite -> exit code 2
    r2 = runner.invoke(root_cli, ["skills", "export", str(dest)])
    assert r2.exit_code == int(CliExitCode.USAGE)

    # With --overwrite -> succeeds
    r3 = runner.invoke(root_cli, ["skills", "export", str(dest), "--overwrite"])
    assert r3.exit_code == 0
    assert "Exported 13 MAACP skill(s)" in r3.output


def test_doctor_command_json_and_human(tmp_path: Path) -> None:
    runner = CliRunner()
    data_dir = tmp_path / "doctor_home"

    r_json = runner.invoke(root_cli, ["doctor", "--data-dir", str(data_dir), "--json"])
    assert r_json.exit_code == 0, r_json.output
    report = json.loads(r_json.output)
    assert report["ok"] is True
    names = {c["name"] for c in report["checks"]}
    assert {
        "python",
        "platform_runtime",
        "data_dir",
        "core",
        "adb",
        "emulators",
        "port",
        "daemon",
    }.issubset(names)

    r_human = runner.invoke(root_cli, ["doctor", "--data-dir", str(data_dir)])
    assert r_human.exit_code == 0
    assert "MAACP Doctor" in r_human.output
    assert "Overall: HEALTHY" in r_human.output

def test_daemon_logs_tail_level_and_rotation_follow(tmp_path: Path) -> None:
    log_file = tmp_path / "daemon.log"
    entries = [
        json.dumps({"ts": "2026-12-19T10:00:00Z", "level": "DEBUG", "msg": "debug-1"}),
        json.dumps({"ts": "2026-12-19T10:00:01Z", "level": "INFO", "msg": "info-1"}),
        json.dumps({"ts": "2026-12-19T10:00:02Z", "level": "WARNING", "msg": "warn-1"}),
        json.dumps({"ts": "2026-12-19T10:00:03Z", "level": "ERROR", "msg": "err-1"}),
    ]
    log_file.write_text("\n".join(entries) + "\n", encoding="utf-8")

    # tail + level filtering
    lines_all, _, _ = tail_log_lines(log_file, tail=2)
    assert len(lines_all) == 2
    assert "warn-1" in lines_all[0]

    lines_warn, _, _ = tail_log_lines(log_file, tail=10, level="WARNING")
    assert len(lines_warn) == 2
    assert all("DEBUG" not in ln and "INFO" not in ln for ln in lines_warn)

    # CLI mutually exclusive --worker and --core
    runner = CliRunner()
    r_bad = runner.invoke(
        root_cli, ["daemon", "logs", "--worker", "a", "--core", "b"]
    )
    assert r_bad.exit_code == int(CliExitCode.USAGE)

    # Follow across real log rotation (rename old file + create new file)
    collected: list[str] = []
    stop_evt = threading.Event()
    follower = threading.Thread(
        target=follow_log_file,
        kwargs={
            "path": log_file,
            "tail": 1,
            "poll_interval_s": 0.03,
            "output_fn": collected.append,
            "stop_event": stop_evt,
        },
        daemon=True,
    )
    follower.start()
    try:
        # Wait for initial tail line
        deadline = time.monotonic() + 2.0
        while not collected and time.monotonic() < deadline:
            time.sleep(0.02)
        assert any("err-1" in ln for ln in collected)

        # Append line before rotation
        with log_file.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps({"level": "INFO", "msg": "before-rotate"}) + "\n")
        deadline = time.monotonic() + 2.0
        while not any("before-rotate" in ln for ln in collected) and time.monotonic() < deadline:
            time.sleep(0.02)
        assert any("before-rotate" in ln for ln in collected)

        # Rotate log file (rename -> new inode)
        rotated_backup = tmp_path / "daemon.log.1"
        log_file.rename(rotated_backup)
        log_file.write_text(
            json.dumps({"level": "INFO", "msg": "after-rotate-1"}) + "\n",
            encoding="utf-8",
        )

        deadline = time.monotonic() + 2.0
        while not any("after-rotate-1" in ln for ln in collected) and time.monotonic() < deadline:
            time.sleep(0.02)
        assert any("after-rotate-1" in ln for ln in collected)
    finally:
        stop_evt.set()
        follower.join(timeout=2.0)


def test_serve_mode_resolution_and_dispatch(
    maacp_paths: Paths,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    settings = Settings.load(data_dir=maacp_paths.home, env={})

    assert serve_cmd.resolve_serve_mode(settings, mode=None, standalone=False) == "auto"
    assert serve_cmd.resolve_serve_mode(settings, mode=None, standalone=True) == "standalone"
    assert serve_cmd.resolve_serve_mode(settings, mode="proxy", standalone=False) == "proxy"

    with pytest.raises(MaacpError) as conflict:
        serve_cmd.resolve_serve_mode(settings, mode="proxy", standalone=True)
    assert conflict.value.code == ErrorCode.SCHEMA_INVALID

    calls: list[str] = []
    monkeypatch.setattr(serve_cmd, "is_daemon_alive", lambda *_a, **_kw: (False, None))

    # proxy mode when daemon not alive -> DAEMON_UNAVAILABLE
    with pytest.raises(MaacpError) as no_daemon:
        serve_cmd.execute_serve(settings, mode="proxy")
    assert no_daemon.value.code == ErrorCode.DAEMON_UNAVAILABLE

    # auto mode with autostart=True -> starts daemon then runs proxy
    rc1 = serve_cmd.execute_serve(
        settings,
        mode="auto",
        start_daemon_fn=lambda *_a, **_kw: calls.append("start_daemon"),
        run_proxy_fn=lambda *_a, **_kw: (calls.append("run_proxy") or 0),
        run_standalone_fn=lambda *_a, **_kw: (calls.append("run_standalone") or 0),
    )
    assert rc1 == 0
    assert calls == ["start_daemon", "run_proxy"]

    # auto mode with --no-autostart -> falls back to standalone
    calls.clear()
    rc2 = serve_cmd.execute_serve(
        settings,
        mode="auto",
        no_autostart=True,
        start_daemon_fn=lambda *_a, **_kw: calls.append("start_daemon"),
        run_proxy_fn=lambda *_a, **_kw: (calls.append("run_proxy") or 0),
        run_standalone_fn=lambda *_a, **_kw: (calls.append("run_standalone") or 0),
    )
    assert rc2 == 0
    assert calls == ["run_standalone"]

    # daemon_cmd exit code mapping sanity
    assert (
        daemon_cmd.exit_code_for_error(
            MaacpError(ErrorCode.TIMEOUT, "timeout", details={"stop_timeout": True})
        )
        == int(CliExitCode.STOP_TIMEOUT)
    )
    assert (
        daemon_cmd.exit_code_for_error(MaacpError(ErrorCode.DATA_DIR_LOCKED, "locked"))
        == int(CliExitCode.DATA_DIR_LOCKED)
    )
    assert (
        daemon_cmd.exit_code_for_error(MaacpError(ErrorCode.PORT_IN_USE, "busy"))
        == int(CliExitCode.ERROR)
    )


def test_daemon_status_not_running_exit_code_3(tmp_path: Path) -> None:
    runner = CliRunner()
    res = runner.invoke(
        root_cli, ["daemon", "status", "--data-dir", str(tmp_path / "empty"), "--json"]
    )
    assert res.exit_code == int(CliExitCode.DAEMON_NOT_RUNNING)
    data = json.loads(res.output)
    assert data["running"] is False
