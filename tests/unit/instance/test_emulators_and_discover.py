# SPDX-License-Identifier: AGPL-3.0-only
"""Unit tests for all 8 emulator detectors and `discover_devices`."""

from __future__ import annotations

import asyncio
import json
import sys
from pathlib import Path
from typing import Any

import pytest

from maacp.errors import ErrorCode, MaacpError
from maacp.instance.adb import AdbDeviceEntry, AdbExecResult, AdbHelper, AdbLocation
from maacp.instance.discover import (
    classify_adb_device,
    discover_devices,
    is_core_installed,
    load_available_configs,
    parse_resource_config_names,
    probe_tcp_port,
    select_suggested_config,
)
from maacp.instance.emulators import (
    EmulatorCandidate,
    EmulatorDetectionBundle,
    detect_all_emulators,
    run_subprocess_text,
    strip_windows_exe_path,
)
from maacp.instance.emulators.bluestacks import (
    detect_bluestacks,
    parse_bluestacks_conf,
)
from maacp.instance.emulators.ldplayer import (
    detect_ldplayer,
    find_ldplayer_install_dir,
    parse_ldconsole_list2,
)
from maacp.instance.emulators.memu import detect_memu, find_memu_install_dir, is_memu_port
from maacp.instance.emulators.mumu import (
    detect_mumu,
    find_mumu_install_dir,
    is_mumu_port,
    parse_mumu_manager_info,
)
from maacp.instance.emulators.nox import detect_nox, find_nox_install_dir, is_nox_port
from maacp.instance.emulators.playcover import detect_playcover
from maacp.instance.emulators.redroid import classify_redroid_device, detect_redroid
from maacp.instance.emulators.waydroid import detect_waydroid, parse_waydroid_status
from maacp.paths import Paths
from maacp.util.platform import PlatformInfo

# ---------------------------------------------------------------------------
# MuMu12 / MuMu6 tests
# ---------------------------------------------------------------------------


def test_mumu_registry_and_manager_single_and_multi_instance() -> None:
    reg = {
        (
            "HKLM",
            r"SOFTWARE\WOW6432Node\Microsoft\Windows\CurrentVersion\Uninstall\MuMuPlayer-12.0",
            "DisplayIcon",
        ): r'"D:\Program Files\Netease\MuMuPlayer-12.0\shell\MuMuPlayer.exe",0',
    }
    install_dir = find_mumu_install_dir(registry_reader=lambda h, k, v: reg.get((h, k, v)))
    assert install_dir == r"D:\Program Files\Netease\MuMuPlayer-12.0"

    # Single-instance JSON
    single_json = json.dumps(
        {
            "index": 0,
            "name": "MuMu模拟器12",
            "adb_host_ip": "127.0.0.1",
            "adb_port": 16384,
            "is_android_started": True,
        }
    )
    cands = parse_mumu_manager_info(single_json, install_dir=install_dir)
    assert len(cands) == 1
    assert cands[0].emulator == "MuMuEmulator12"
    assert cands[0].address == "127.0.0.1:16384"
    assert cands[0].running is True
    assert cands[0].extras == {
        "name": "MuMuEmulator12",
        "json": {"path": install_dir, "index": 0, "display": 0},
    }

    # Multi-instance JSON map
    multi_json = json.dumps(
        {
            "0": {
                "index": 0,
                "name": "主实例",
                "adb_host_ip": "127.0.0.1",
                "adb_port": 16384,
                "is_android_started": True,
            },
            "1": {
                "index": 1,
                "name": "小号",
                "adb_host_ip": "127.0.0.1",
                "adb_port": 16416,
                "is_android_started": False,
            },
        }
    )
    cands_multi = parse_mumu_manager_info(multi_json, install_dir=install_dir)
    assert len(cands_multi) == 2
    assert {c.address for c in cands_multi} == {"127.0.0.1:16384", "127.0.0.1:16416"}
    assert cands_multi[1].extras == {
        "name": "MuMuEmulator12",
        "json": {"path": install_dir, "index": 1, "display": 0},
    }

    assert is_mumu_port(16384)
    assert is_mumu_port(16416)
    assert is_mumu_port(7555)
    assert not is_mumu_port(16385)


async def test_detect_mumu_windows_mocked() -> None:
    reg = {
        (
            "HKLM",
            r"SOFTWARE\WOW6432Node\Microsoft\Windows\CurrentVersion\Uninstall\MuMuPlayer-12.0",
            "InstallLocation",
        ): r"D:\MuMu",
    }

    async def fake_runner(argv: list[str], timeout_s: float) -> tuple[int, str, str]:
        del timeout_s
        assert argv[1:] == ["info", "-v", "all"]
        return (
            0,
            json.dumps({"index": 0, "name": "MuMu", "adb_port": 16384, "is_android_started": True}),
            "",
        )

    bundle = await detect_mumu(
        platform_info=PlatformInfo("windows", "x64"),
        runner=fake_runner,
        registry_reader=lambda h, k, v: reg.get((h, k, v)),
    )
    assert len(bundle.candidates) == 1
    assert r"D:\MuMu\shell\adb.exe" in bundle.adb_candidates
    assert r"D:\MuMu\nx_main\adb.exe" in bundle.adb_candidates
    assert ("127.0.0.1", 16384, "MuMuEmulator12") in bundle.probe_targets


# ---------------------------------------------------------------------------
# LDPlayer tests
# ---------------------------------------------------------------------------


def test_ldplayer_registry_and_ldconsole_list2() -> None:
    reg = {("HKCU", r"Software\leidian\LDPlayer9", "InstallDir"): r"D:\LDPlayer\LDPlayer9"}
    install_dir = find_ldplayer_install_dir(registry_reader=lambda h, k, v: reg.get((h, k, v)))
    assert install_dir == r"D:\LDPlayer\LDPlayer9"

    sample_csv = (
        "0,雷电模拟器,131204,131206,1,4321,8765,1280,720,240\n"
        "1,雷电模拟器-1,0,0,0,-1,-1,1280,720,240\n"
    )
    cands = parse_ldconsole_list2(sample_csv, install_dir=install_dir)
    assert len(cands) == 2
    assert cands[0].emulator == "LDPlayer"
    assert cands[0].address == "127.0.0.1:5555"
    assert cands[0].extra_addresses == ("emulator-5554",)
    assert cands[0].running is True
    assert cands[0].extras == {
        "name": "LDPlayer",
        "json": {"path": install_dir, "index": 0, "pid": 4321},
    }
    assert cands[1].address == "127.0.0.1:5557"
    assert cands[1].running is False


async def test_detect_ldplayer_windows_mocked() -> None:
    reg = {("HKCU", r"Software\leidian\LDPlayer9", "InstallDir"): r"C:\LDPlayer9"}

    async def fake_runner(argv: list[str], timeout_s: float) -> tuple[int, str, str]:
        del timeout_s
        assert argv == [r"C:\LDPlayer9\ldconsole.exe", "list2"]
        return (0, "0,LD9,10,11,1,9999,8888\n", "")

    bundle = await detect_ldplayer(
        platform_info=PlatformInfo("windows", "x64"),
        runner=fake_runner,
        registry_reader=lambda h, k, v: reg.get((h, k, v)),
    )
    assert len(bundle.candidates) == 1
    assert bundle.candidates[0].extras is not None
    assert bundle.candidates[0].extras["json"]["pid"] == 9999
    assert r"C:\LDPlayer9\adb.exe" in bundle.adb_candidates


# ---------------------------------------------------------------------------
# BlueStacks, Nox, MEmu, Waydroid, Redroid, PlayCover tests
# ---------------------------------------------------------------------------


def test_bluestacks_conf_parser() -> None:
    conf = """
    bst.instance.Pie64.display_name="BlueStacks Pie64"
    bst.instance.Pie64.status.adb_port="5555"
    bst.instance.Pie64_1.display_name="Arknights Alt"
    bst.instance.Pie64_1.status.adb_port="5565"
    """
    cands = parse_bluestacks_conf(conf, install_dir=r"C:\Program Files\BlueStacks_nxt")
    assert len(cands) == 2
    assert cands[0].emulator == "BlueStacks"
    assert cands[0].address == "127.0.0.1:5555"
    assert cands[0].name == "BlueStacks Pie64"
    assert cands[1].address == "127.0.0.1:5565"
    assert cands[0].adb_candidates == (r"C:\Program Files\BlueStacks_nxt\HD-Adb.exe",)


async def test_detect_bluestacks_with_temp_conf(tmp_path: Path) -> None:
    data_dir = tmp_path / "bs_data"
    data_dir.mkdir()
    (data_dir / "bluestacks.conf").write_text(
        'bst.instance.Nougat64.status.adb_port="5575"\n',
        encoding="utf-8",
    )
    reg = {
        ("HKLM", r"SOFTWARE\BlueStacks_nxt", "InstallDir"): r"C:\BlueStacks",
        ("HKLM", r"SOFTWARE\BlueStacks_nxt", "UserDefinedDir"): str(data_dir),
    }
    bundle = await detect_bluestacks(
        platform_info=PlatformInfo("windows", "x64"),
        registry_reader=lambda h, k, v: reg.get((h, k, v)),
    )
    assert any(c.address == "127.0.0.1:5575" for c in bundle.candidates)
    assert r"C:\BlueStacks\HD-Adb.exe" in bundle.adb_candidates


async def test_nox_and_memu_detectors() -> None:
    nox_reg = {
        (
            "HKLM",
            r"SOFTWARE\WOW6432Node\Microsoft\Windows\CurrentVersion\Uninstall\Nox",
            "DisplayIcon",
        ): r"D:\Nox\bin\Nox.exe,0"
    }
    assert find_nox_install_dir(registry_reader=lambda h, k, v: nox_reg.get((h, k, v))) == r"D:\Nox"
    assert is_nox_port(62001)
    assert is_nox_port(62025)
    nox_bundle = await detect_nox(
        platform_info=PlatformInfo("windows", "x64"),
        registry_reader=lambda h, k, v: nox_reg.get((h, k, v)),
    )
    assert r"D:\Nox\bin\nox_adb.exe" in nox_bundle.adb_candidates
    assert ("127.0.0.1", 62001, "Nox") in nox_bundle.probe_targets

    memu_reg = {
        ("HKLM", r"SOFTWARE\Microvirt\MEmu", "InstallDir"): r"D:\Microvirt\MEmu",
    }
    assert (
        find_memu_install_dir(registry_reader=lambda h, k, v: memu_reg.get((h, k, v)))
        == r"D:\Microvirt\MEmu"
    )
    assert is_memu_port(21503)
    assert is_memu_port(21513)
    assert not is_memu_port(21504)
    memu_bundle = await detect_memu(
        platform_info=PlatformInfo("windows", "x64"),
        registry_reader=lambda h, k, v: memu_reg.get((h, k, v)),
    )
    assert r"D:\Microvirt\MEmu\adb.exe" in memu_bundle.adb_candidates
    assert ("127.0.0.1", 21503, "MEmu") in memu_bundle.probe_targets


async def test_waydroid_parser_and_detector() -> None:
    status_out = (
        "Session:\tRUNNING\n"
        "Container:\tRUNNING\n"
        "Vendor type:\tMAINLINE\n"
        "IP address:\t192.168.240.112\n"
        "Session user:\tzzk(1000)\n"
    )
    cand = parse_waydroid_status(status_out)
    assert cand is not None
    assert cand.emulator == "Waydroid"
    assert cand.address == "192.168.240.112:5555"
    assert cand.suggested_config == "CompatPOSIXShell"
    assert cand.running is True

    assert parse_waydroid_status("Session:\tSTOPPED\nIP address:\tUNKNOWN\n") is None

    async def fake_runner(argv: list[str], timeout_s: float) -> tuple[int, str, str]:
        del argv, timeout_s
        return (0, status_out, "")

    bundle = await detect_waydroid(
        platform_info=PlatformInfo("linux", "x64"),
        runner=fake_runner,
    )
    assert len(bundle.candidates) == 1
    assert ("192.168.240.112", 5555, "Waydroid") in bundle.probe_targets

    # Non-Linux skips waydroid
    win_bundle = await detect_waydroid(
        platform_info=PlatformInfo("windows", "x64"),
        runner=fake_runner,
    )
    assert win_bundle.candidates == []


async def test_redroid_and_playcover_detectors() -> None:
    assert classify_redroid_device(
        address="127.0.0.1:5555",
        model="redroid11_arm64",
        product="redroid_arm64",
    )
    red_bundle = await detect_redroid(platform_info=PlatformInfo("linux", "arm64"))
    assert ("127.0.0.1", 5555, "Redroid") in red_bundle.probe_targets
    assert ("127.0.0.1", 5556, "Redroid") in red_bundle.probe_targets

    pc_bundle = await detect_playcover(
        platform_info=PlatformInfo("macos", "arm64"),
        path_exists_fn=lambda p: p == Path("/Applications/PlayCover.app"),
    )
    assert len(pc_bundle.candidates) == 1
    assert pc_bundle.candidates[0].emulator == "PlayCover"
    assert pc_bundle.candidates[0].address == "127.0.0.1:1717"
    assert pc_bundle.candidates[0].suggested_config == "CompatMac"
    assert pc_bundle.candidates[0].suggested_touch_mode == "MacPlayTools"

    # Non-macOS skips PlayCover
    linux_pc = await detect_playcover(platform_info=PlatformInfo("linux", "x64"))
    assert linux_pc.candidates == []
    assert linux_pc.probe_targets == []


# ---------------------------------------------------------------------------
# Resource config.json parsing & discover_devices integration tests
# ---------------------------------------------------------------------------


def test_resource_config_json_loading(maacp_paths: Paths) -> None:
    assert is_core_installed(maacp_paths) is False
    assert load_available_configs(maacp_paths) == []

    # Install fake core with resource/config.json (nested "connection" shape)
    core_ver = maacp_paths.core_version_dir("v6.23.5")
    (core_ver / "resource").mkdir(parents=True)
    (core_ver / "resource" / "config.json").write_text(
        json.dumps(
            {
                "connection": {
                    "General": {"connect": ["adb"]},
                    "CompatMac": {"connect": ["adb"]},
                    "CompatPOSIXShell": {"connect": ["adb"]},
                }
            }
        ),
        encoding="utf-8",
    )
    maacp_paths.core_current_json.write_text(
        json.dumps({"tag": "v6.23.5", "path": "versions/v6.23.5"}),
        encoding="utf-8",
    )
    assert is_core_installed(maacp_paths) is True

    # Also install resource overlay with top-level profile dict
    sha_dir = maacp_paths.resource_overlay_sha_dir("abc123")
    (sha_dir / "resource").mkdir(parents=True)
    (sha_dir / "resource" / "config.json").write_text(
        json.dumps(
            {
                "_comment": "overlay",
                "General": {},
                "MuMuPlayer12": {},
            }
        ),
        encoding="utf-8",
    )
    maacp_paths.resource_overlay_current_json.write_text(
        json.dumps({"sha": "abc123"}),
        encoding="utf-8",
    )

    configs = load_available_configs(maacp_paths)
    assert "General" in configs
    assert "MuMuPlayer12" in configs
    assert "CompatMac" in configs
    assert "CompatPOSIXShell" in configs
    assert "_comment" not in configs

    assert parse_resource_config_names({"_meta": {}, "General": {}, "CompatMac": {}}) == [
        "General",
        "CompatMac",
    ]
    assert (
        select_suggested_config(
            "PlayCover",
            configs,
            platform_info=PlatformInfo("macos", "arm64"),
        )
        == "CompatMac"
    )
    assert (
        select_suggested_config(
            "Waydroid",
            configs,
            platform_info=PlatformInfo("linux", "x64"),
        )
        == "CompatPOSIXShell"
    )


async def test_probe_tcp_port_real_localhost_socket() -> None:
    async def _noop_client(
        reader: asyncio.StreamReader,
        writer: asyncio.StreamWriter,
    ) -> None:
        del reader
        writer.close()
        await writer.wait_closed()

    server = await asyncio.start_server(_noop_client, "127.0.0.1", 0)
    try:
        sock = server.sockets[0]
        open_port = sock.getsockname()[1]
        assert await probe_tcp_port("127.0.0.1", open_port, timeout_s=1.0) is True
    finally:
        server.close()
        await server.wait_closed()

    # Closed port returns False quickly
    assert await probe_tcp_port("127.0.0.1", open_port, timeout_s=0.3) is False


class _StubDiscoverAdbHelper(AdbHelper):
    """Stub AdbHelper asserting `adb connect` is never called during discovery."""

    def __init__(self, entries: list[AdbDeviceEntry]) -> None:
        super().__init__(adb_path="/usr/bin/adb")
        self._entries = entries
        self.called_args: list[list[str]] = []

    def locate(self, *, adb_path: str | None = None, emulator_candidates: Any = ()) -> AdbLocation:
        del adb_path, emulator_candidates
        return AdbLocation(path="/usr/bin/adb", source="PATH")

    async def exec(
        self,
        args: list[str],
        *,
        timeout_s: float = 10.0,
        adb_path: str | None = None,
        check: bool = True,
    ) -> AdbExecResult:
        del timeout_s, adb_path, check
        self.called_args.append(list(args))
        raise AssertionError("exec should not be called directly when version/devices overridden")

    async def version(self, *, adb_path: str | None = None, timeout_s: float = 5.0) -> str:
        del adb_path, timeout_s
        self.called_args.append(["version"])
        return "1.0.41"

    async def devices(
        self,
        adb_path: str | None = None,
        *,
        timeout_s: float = 10.0,
    ) -> list[AdbDeviceEntry]:
        del adb_path, timeout_s
        self.called_args.append(["devices", "-l"])
        return list(self._entries)


async def test_discover_devices_merges_adb_tcp_extras_and_never_runs_adb_connect(
    maacp_paths: Paths,
) -> None:
    core_ver = maacp_paths.core_version_dir("v6.23.5")
    (core_ver / "resource").mkdir(parents=True)
    (core_ver / "resource" / "config.json").write_text(
        json.dumps({"connection": {"General": {}, "CompatMac": {}, "CompatPOSIXShell": {}}}),
        encoding="utf-8",
    )
    maacp_paths.core_current_json.write_text(
        json.dumps({"tag": "v6.23.5", "path": "versions/v6.23.5"}),
        encoding="utf-8",
    )

    mumu_cand = EmulatorCandidate(
        emulator="MuMuEmulator12",
        address="127.0.0.1:16384",
        port=16384,
        name="MuMu12-Main",
        index=0,
        install_dir=r"D:\MuMu",
        suggested_config="General",
        suggested_touch_mode="maatouch",
        extras={"name": "MuMuEmulator12", "json": {"path": r"D:\MuMu", "index": 0, "display": 0}},
    )

    async def fake_emu_detect(*, platform_info: PlatformInfo) -> EmulatorDetectionBundle:
        del platform_info
        return EmulatorDetectionBundle(
            candidates=[mumu_cand],
            adb_candidates=[r"D:\MuMu\shell\adb.exe"],
            probe_targets=[
                ("127.0.0.1", 16384, "MuMuEmulator12"),
                ("127.0.0.1", 16416, "MuMuEmulator12"),
            ],
        )

    async def fake_probe(host: str, port: int, timeout_s: float) -> bool:
        del host, timeout_s
        return port in {16384, 16416, 5599}

    adb_stub = _StubDiscoverAdbHelper(
        entries=[
            AdbDeviceEntry(address="127.0.0.1:16384", state="device", model="MuMu"),
            AdbDeviceEntry(
                address="R58M123456A",
                state="device",
                model="SM_G9600",
                usb="1-2",
            ),
        ]
    )

    res = await discover_devices(
        paths=maacp_paths,
        extra_ports=[5599],
        include_emulator_extras=True,
        adb_helper=adb_stub,
        tcp_probe_fn=fake_probe,
        emulator_detector_fn=fake_emu_detect,
        platform_info=PlatformInfo("windows", "x64"),
    )

    assert res["ok"] is True
    assert res["adb"] == {"path": "/usr/bin/adb", "version": "1.0.41", "source": "PATH"}
    assert res["core_installed"] is True
    assert res["available_configs"] == ["General", "CompatMac", "CompatPOSIXShell"]

    # Strictly NO `adb connect` invocation!
    assert all("connect" not in args for args in adb_stub.called_args)

    by_addr = {d["address"]: d for d in res["devices"]}
    # 16384 enriched from MuMu candidate (and NOT duplicated as tcp_open)
    assert len(res["devices"]) == 4
    assert by_addr["127.0.0.1:16384"]["state"] == "device"
    assert by_addr["127.0.0.1:16384"]["emulator"] == "MuMuEmulator12"
    assert by_addr["127.0.0.1:16384"]["suggested"]["extras"] == mumu_cand.extras
    # Physical USB device
    assert by_addr["R58M123456A"]["emulator"] == "physical"
    assert "extras" not in by_addr["R58M123456A"]["suggested"]
    # Open TCP ports discovered without `adb connect`
    assert by_addr["127.0.0.1:16416"]["state"] == "tcp_open"
    assert by_addr["127.0.0.1:16416"]["emulator"] == "MuMuEmulator12"
    assert by_addr["127.0.0.1:5599"]["state"] == "tcp_open"

    # include_emulator_extras=False strips extras
    res_no_extras = await discover_devices(
        paths=maacp_paths,
        include_emulator_extras=False,
        adb_helper=adb_stub,
        tcp_probe_fn=fake_probe,
        emulator_detector_fn=fake_emu_detect,
        platform_info=PlatformInfo("windows", "x64"),
    )
    by_addr2 = {d["address"]: d for d in res_no_extras["devices"]}
    assert "extras" not in by_addr2["127.0.0.1:16384"]["suggested"]


async def test_discover_devices_invalid_extra_ports(maacp_paths: Paths) -> None:
    with pytest.raises(MaacpError) as exc_info:
        await discover_devices(paths=maacp_paths, extra_ports=[70000])
    assert exc_info.value.code == ErrorCode.SCHEMA_INVALID


@pytest.mark.parametrize(
    ("entry", "expected_emulator"),
    [
        (AdbDeviceEntry("127.0.0.1:16384", "device", model="MuMu"), "MuMuEmulator12"),
        (AdbDeviceEntry("emulator-5554", "device", model="LDPlayer"), "LDPlayer"),
        (AdbDeviceEntry("127.0.0.1:5565", "device"), "BlueStacks"),
        (AdbDeviceEntry("127.0.0.1:62001", "device"), "Nox"),
        (AdbDeviceEntry("127.0.0.1:21503", "device"), "MEmu"),
        (AdbDeviceEntry("192.168.240.112:5555", "device"), "Waydroid"),
        (AdbDeviceEntry("127.0.0.1:5555", "device", model="redroid11_x86_64"), "Redroid"),
        (AdbDeviceEntry("127.0.0.1:1717", "device"), "PlayCover"),
        (AdbDeviceEntry("ABC123456", "device", usb="1-1"), "physical"),
        (AdbDeviceEntry("192.168.1.50:5555", "device"), "unknown"),
    ],
)
def test_classify_adb_device_all_emulators(
    entry: AdbDeviceEntry,
    expected_emulator: str,
) -> None:
    emulator, _ = classify_adb_device(entry, {})
    assert emulator == expected_emulator


def test_select_suggested_config_all_emulators_and_fallbacks() -> None:
    configs = ["General", "CompatMac", "CompatPOSIXShell", "LDPlayer"]
    win = PlatformInfo("windows", "x64")
    mac = PlatformInfo("macos", "arm64")
    assert select_suggested_config("MuMuEmulator12", configs, platform_info=win) == "General"
    assert select_suggested_config("LDPlayer", configs, platform_info=win) == "General"
    assert select_suggested_config("BlueStacks", configs, platform_info=win) == "General"
    assert select_suggested_config("Nox", configs, platform_info=win) == "General"
    assert select_suggested_config("MEmu", configs, platform_info=win) == "General"
    assert select_suggested_config("Redroid", configs, platform_info=win) == "General"
    assert select_suggested_config("physical", configs, platform_info=mac) == "General"
    assert select_suggested_config("unknown", [], platform_info=win) == "General"
    assert select_suggested_config("unknown", ["CustomOnly"], platform_info=win) == "CustomOnly"


async def test_detect_all_emulators_and_subprocess_helper() -> None:
    async def fake_runner(argv: list[str], timeout_s: float) -> tuple[int, str, str]:
        del argv, timeout_s
        return (1, "", "")

    bundle = await detect_all_emulators(
        platform_info=PlatformInfo("windows", "x64"),
        runner=fake_runner,
        registry_reader=lambda h, k, v: None,
    )
    ports = {port for _, port, _ in bundle.probe_targets}
    assert {16384, 7555, 5555, 62001, 21503}.issubset(ports)

    # Real run_subprocess_text success, missing binary, and timeout
    rc, out, _ = await run_subprocess_text([sys.executable, "-c", "print('ok')"], 5.0)
    assert rc == 0 and out.strip() == "ok"
    rc_miss, _, _ = await run_subprocess_text(["/nonexistent/maacp-helper"], 2.0)
    assert rc_miss == -1
    rc_to, _, err_to = await run_subprocess_text(
        [sys.executable, "-c", "import time; time.sleep(10)"],
        0.1,
    )
    assert rc_to == -1 and "timeout" in err_to

    assert strip_windows_exe_path(r'"C:\Tools\app.exe",0') == r"C:\Tools"
    assert strip_windows_exe_path("") == ""
