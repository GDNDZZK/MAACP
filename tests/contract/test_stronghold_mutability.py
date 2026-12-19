# SPDX-License-Identifier: AGPL-3.0-only
"""Contract tests for `StrongholdProtocolTaskSpec` V6 runtime mutability policy.

Aligned with MCP_SPEC.md §5.1 and IMPLEMENTATION_PLAN.md §6 Verification Item V6:
- Main path (V6 default): upstream MAA documentation does not declare runtime
  mutability for `StrongholdProtocol`, so ALL parameters are treated as immutable
  (`runtime_mutable: false`) and `RunManager.update_params()` MUST reject every
  field with `ErrorCode.PARAM_NOT_MUTABLE`.
- Real-device verification hook (V6 fallback path):
  1. `parse_mutability_probe_override()` reads `MAACP_STRONGHOLD_MUTABLE_OVERRIDE`
     (comma-separated field names) or `MAACP_STRONGHOLD_PROBE_REPORT` (JSON file
     emitted by real-Core probing) so W12 real-device results can be audited
     deterministically against `StrongholdProtocol.json`.
  2. `@pytest.mark.e2e` `test_stronghold_real_core_mutability_probe` provides an
     opt-in (`MAACP_E2E_STRONGHOLD_PROBE=1`) probe against a live MaaCore instance
     to verify each parameter via `AsstSetTaskParams` and save a JSON probe report.
"""

from __future__ import annotations

import asyncio
import json
import os
from pathlib import Path
from typing import Any

import pytest

from maacp.config import Settings
from maacp.errors import ErrorCode, MaacpError
from maacp.instance.state import InstanceInfo, InstanceState
from maacp.paths import Paths
from maacp.runs.manager import CoreBackendRunDriver, RunManager
from maacp.runs.store import RunStore
from maacp.store.db import Database
from maacp.store.refs import RefStore
from maacp.tasks.registry import build_default_registry
from maacp.tasks.stronghold_protocol import StrongholdProtocolTaskSpec
from maacp.worker.backend import FakeBackend, FakeScenarioEvent

ALL_STRONGHOLD_FIELDS: tuple[str, ...] = (
    "attempts",
    "enable",
    "mode",
    "runs",
    "target",
    "theme",
)

SAMPLE_PATCH_VALUES: dict[str, Any] = {
    "enable": False,
    "mode": "score",
    "theme": "Alliance",
    "target": 6,
    "runs": 10,
    "attempts": 5,
}


def parse_mutability_probe_override() -> set[str] | None:
    """Read optional V6 real-Core mutability probe results from environment variables.

    Supported hooks:
    - `MAACP_STRONGHOLD_MUTABLE_OVERRIDE`: comma-separated field names observed as
      mutable on real MaaCore (e.g. `"runs,attempts"`, or `"none"` for empty set).
    - `MAACP_STRONGHOLD_PROBE_REPORT`: path to a JSON file containing
      `{"mutable_fields": [...]}` or `{"results": {"runs": true, ...}}`.
    """
    raw_override = os.environ.get("MAACP_STRONGHOLD_MUTABLE_OVERRIDE", "").strip()
    if raw_override:
        if raw_override.lower() in {"none", "empty", "-"}:
            return set()
        return {part.strip() for part in raw_override.split(",") if part.strip()}

    report_path = os.environ.get("MAACP_STRONGHOLD_PROBE_REPORT", "").strip()
    if report_path:
        path = Path(report_path)
        if path.is_file():
            payload = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(payload, dict):
                if isinstance(payload.get("mutable_fields"), list):
                    return {str(f) for f in payload["mutable_fields"]}
                results = payload.get("results")
                if isinstance(results, dict):
                    return {str(k) for k, v in results.items() if v is True}
    return None


class _SlowStrongholdScenarioLoader:
    """In-memory FakeScenarioLoader keeping StrongholdProtocol running long enough to patch."""

    def load(self, scenario: str | Path) -> list[FakeScenarioEvent]:
        return [
            FakeScenarioEvent(
                msg=10001,
                details={"taskchain": "StrongholdProtocol", "taskid": 1},
                delay_ms=0,
            ),
            FakeScenarioEvent(
                msg=20001,
                details={
                    "class": "ProcessTask",
                    "subtask": "ProcessTask",
                    "taskchain": "StrongholdProtocol",
                    "taskid": 1,
                    "details": {"task": "StrongholdProtocolStart", "exec_times": 1},
                },
                delay_ms=50,
            ),
            # Long delay so run stays active while update_params is tested; stopped via AsstStop
            FakeScenarioEvent(
                msg=10002,
                details={"taskchain": "StrongholdProtocol", "taskid": 1},
                delay_ms=10_000,
            ),
        ]


# ---------------------------------------------------------------------------
# Offline V6 main-path contract tests (run by default)
# ---------------------------------------------------------------------------


def test_stronghold_spec_v6_main_path_all_fields_immutable() -> None:
    """Verify `StrongholdProtocolTaskSpec` marks all fields immutable per V6 main path."""
    registry = build_default_registry(strict=True)
    spec = registry.get("StrongholdProtocol")
    assert isinstance(spec, StrongholdProtocolTaskSpec)

    schema = spec.schema()
    props = schema["properties"]
    assert sorted(props.keys()) == sorted(ALL_STRONGHOLD_FIELDS)

    for field_name in ALL_STRONGHOLD_FIELDS:
        assert props[field_name].get("runtime_mutable") is False, (
            f"StrongholdProtocol.{field_name} must have runtime_mutable=false under V6 main path"
        )

    assert spec.runtime_mutable_fields == []
    assert spec.immutable_fields == list(ALL_STRONGHOLD_FIELDS)
    assert any("V6" in note for note in spec.notes())

    # Check schema_response exposed by maa_task_schema
    resp = registry.schema_response("StrongholdProtocol", core_version="v6.23.5")
    assert resp["ok"] is True
    assert resp["runtime_mutable_fields"] == []
    assert resp["immutable_fields"] == list(ALL_STRONGHOLD_FIELDS)


@pytest.mark.asyncio
async def test_stronghold_run_update_params_rejects_every_field_while_running(
    test_db: Database,
    maacp_paths: Paths,
    test_settings: Settings,
    ref_store: RefStore,
) -> None:
    """Verify `RunManager.update_params()` rejects patching every StrongholdProtocol field."""
    driver = CoreBackendRunDriver()
    backend = FakeBackend(
        scenario="slow_stronghold",
        loader=_SlowStrongholdScenarioLoader(),
    )
    driver.register_instance(
        InstanceInfo(
            instance_id="sh-inst",
            address="127.0.0.1:16384",
            state=InstanceState.IDLE,
            uuid="sh-uuid-001",
            core_version="v6.23.5",
        ),
        backend,
    )
    mgr = RunManager(
        driver=driver,
        registry=build_default_registry(strict=True),
        store=RunStore(test_db, maacp_paths),
        settings=test_settings,
        paths=maacp_paths,
        refs=ref_store,
    )

    initial_params = {
        "mode": "badge",
        "theme": "Regulation",
        "target": 3,
        "runs": 60,
        "attempts": 0,
    }
    started = await mgr.start("sh-inst", "StrongholdProtocol", initial_params, wait_s=0.0)
    run_id = str(started["run_id"])
    assert started["done"] is False
    assert started["state"] == "running"

    try:
        # Attempt to patch each individual parameter
        for field_name, new_value in SAMPLE_PATCH_VALUES.items():
            with pytest.raises(MaacpError) as exc_info:
                await mgr.update_params(run_id, {field_name: new_value})
            err = exc_info.value
            assert err.code == ErrorCode.PARAM_NOT_MUTABLE
            assert err.details is not None
            assert err.details["fields"] == [field_name]
            assert err.details["runtime_mutable_fields"] == []

        # Attempt multi-field patch
        with pytest.raises(MaacpError) as multi_exc:
            await mgr.update_params(run_id, {"runs": 5, "target": 6})
        assert multi_exc.value.code == ErrorCode.PARAM_NOT_MUTABLE
        assert multi_exc.value.details is not None
        assert multi_exc.value.details["fields"] == ["runs", "target"]
    finally:
        stopped = await mgr.stop(run_id, timeout_s=5.0)
        assert stopped["ok"] is True
        assert stopped["state"] in {"stopped", "succeeded"}


def test_stronghold_v6_override_hook_consistency() -> None:
    """Audit `StrongholdProtocolTaskSpec` against an optional real-Core V6 probe override.

    When neither `MAACP_STRONGHOLD_MUTABLE_OVERRIDE` nor `MAACP_STRONGHOLD_PROBE_REPORT`
    is set, this test verifies the hook returns `None` cleanly. When set by a W12 real-Core
    probe, it asserts that `StrongholdProtocol.json` has been updated to match the probed
    mutable field set (per IMPLEMENTATION_PLAN.md §6 V6 fallback path).
    """
    probed_mutable = parse_mutability_probe_override()
    spec = StrongholdProtocolTaskSpec()

    if probed_mutable is None:
        assert spec.runtime_mutable_fields == []
        return

    unknown_fields = probed_mutable - set(ALL_STRONGHOLD_FIELDS)
    assert not unknown_fields, (
        f"Unknown fields in StrongholdProtocol V6 probe override: {sorted(unknown_fields)}"
    )

    actual_mutable = set(spec.runtime_mutable_fields)
    assert actual_mutable == probed_mutable, (
        "StrongholdProtocol V6 real-Core probe mismatch: "
        f"schema runtime_mutable_fields={sorted(actual_mutable)}, "
        f"probed mutable={sorted(probed_mutable)}. "
        "Update src/maacp/tasks/schemas/StrongholdProtocol.json per IMPLEMENTATION_PLAN.md §6 V6."
    )


# ---------------------------------------------------------------------------
# Real-device / Real-Core V6 mutability probe hook (`@pytest.mark.e2e`)
# ---------------------------------------------------------------------------


@pytest.mark.e2e
@pytest.mark.asyncio
async def test_stronghold_real_core_mutability_probe(tmp_path: Path) -> None:
    """Opt-in live MaaCore probe for V6 (`MAACP_E2E_STRONGHOLD_PROBE=1`).

    Requires:
    - `MAACP_E2E_STRONGHOLD_PROBE=1`
    - `MAACP_CORE_DIR` pointing to a real MaaCore library directory
    - `MAACP_E2E_DEVICE` (ADB address, e.g. `127.0.0.1:16384`)
    - Optional `MAACP_E2E_ADB_PATH` (default: `adb`)
    - Optional `MAACP_STRONGHOLD_PROBE_REPORT` (path to write JSON probe results)
    """
    if os.environ.get("MAACP_E2E_STRONGHOLD_PROBE", "").strip() != "1":
        pytest.skip("Set MAACP_E2E_STRONGHOLD_PROBE=1 to run real MaaCore V6 mutability probe")

    core_dir_env = os.environ.get("MAACP_CORE_DIR", "").strip()
    device_addr = os.environ.get("MAACP_E2E_DEVICE", "").strip()
    if not core_dir_env or not device_addr:
        pytest.skip("MAACP_CORE_DIR and MAACP_E2E_DEVICE must be set for live V6 probe")

    from maacp.worker.backend import CtypesBackend
    from maacp.worker.protocol import ConnectArgs, InitArgs, RunArgs, SetParamsArgs

    adb_path = os.environ.get("MAACP_E2E_ADB_PATH", "adb").strip() or "adb"
    backend = CtypesBackend(Path(core_dir_env))
    results: dict[str, bool] = {}

    try:
        backend.init(
            InitArgs(
                user_dir=str(tmp_path / "core-user"),
                resource_dirs=[],
                static_options={},
            )
        )
        backend.create()
        backend.connect(ConnectArgs(adb_path=adb_path, address=device_addr, config="General"))

        base_params: dict[str, Any] = {
            "enable": True,
            "mode": "badge",
            "theme": "Regulation",
            "target": 3,
            "runs": 60,
            "attempts": 0,
        }
        run_res = backend.run(RunArgs(type="StrongholdProtocol", params=base_params))
        await asyncio.sleep(1.0)

        for field_name, patched_val in SAMPLE_PATCH_VALUES.items():
            full_params = dict(base_params)
            full_params[field_name] = patched_val
            try:
                backend.set_params(SetParamsArgs(task_id=run_res.task_id, params=full_params))
                results[field_name] = True
            except MaacpError:
                results[field_name] = False

        backend.stop()
    finally:
        backend.destroy()

    mutable_fields = sorted(k for k, ok in results.items() if ok)
    report_payload = {
        "verification_item": "V6",
        "task_type": "StrongholdProtocol",
        "results": results,
        "mutable_fields": mutable_fields,
    }

    report_out = os.environ.get("MAACP_STRONGHOLD_PROBE_REPORT", "").strip()
    if report_out:
        out_path = Path(report_out)
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(json.dumps(report_payload, indent=2), encoding="utf-8")

    spec = StrongholdProtocolTaskSpec()
    assert spec.runtime_mutable_fields == mutable_fields, (
        f"Real MaaCore V6 probe found mutable_fields={mutable_fields}, "
        f"but StrongholdProtocol.json declares {spec.runtime_mutable_fields}. "
        "Update StrongholdProtocol.json per IMPLEMENTATION_PLAN.md §6 V6."
    )
