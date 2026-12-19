# SPDX-License-Identifier: AGPL-3.0-only
"""Shared pytest fixtures for MAACP unit, integration, and contract tests."""

from __future__ import annotations

import json
from collections.abc import Iterator
from pathlib import Path

import pytest

from maacp.config import Settings
from maacp.paths import Paths
from maacp.store.blobs import BlobStore
from maacp.store.db import Database
from maacp.store.refs import RefStore
from maacp.worker.backend import FakeScenarioEvent, FakeScenarioLoader

FIXTURES_DIR = Path(__file__).resolve().parent / "fixtures"
CORE_EVENTS_FIXTURES_DIR = FIXTURES_DIR / "core_events"


class JsonlFakeScenarioLoader:
    """Default JSONL scenario loader conforming to `FakeScenarioLoader` protocol.

    Scenario files live under `tests/fixtures/core_events/<TaskType>/<name>.jsonl`
    (or any explicit `.jsonl` path). Each non-empty line is a JSON object:
        {"msg": 10001, "details": {...}, "delay_ms": 0}
    or a control directive:
        {"directive": "crash_after", "arg": 3}
    """

    def __init__(self, root: Path = CORE_EVENTS_FIXTURES_DIR) -> None:
        self._root = Path(root)

    def resolve_path(self, scenario: str | Path) -> Path:
        candidate = Path(scenario)
        if candidate.is_file():
            return candidate
        rel = str(scenario)
        if not rel.endswith(".jsonl"):
            rel = f"{rel}.jsonl"
        resolved = self._root / rel
        if not resolved.is_file():
            raise FileNotFoundError(f"Fake scenario not found: {resolved}")
        return resolved

    def load(self, scenario: str | Path) -> list[FakeScenarioEvent]:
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
            events.append(
                FakeScenarioEvent(
                    msg=int(obj.get("msg", -1)),
                    details=dict(obj.get("details", {})),
                    delay_ms=int(obj.get("delay_ms", 0)),
                    directive=str(obj["directive"]) if "directive" in obj else None,
                    directive_arg=obj.get("arg"),
                )
            )
        return events


@pytest.fixture
def maacp_home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Provide an isolated temporary `MAACP_HOME` directory."""
    home = tmp_path / "maacp_home"
    home.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("MAACP_HOME", str(home))
    return home


@pytest.fixture
def maacp_paths(maacp_home: Path) -> Paths:
    """Provide initialized `Paths` rooted at `maacp_home`."""
    paths = Paths.resolve(data_dir=maacp_home, env={})
    paths.ensure_base_dirs()
    return paths


@pytest.fixture
def test_settings(maacp_home: Path) -> Settings:
    """Provide deterministic test `Settings` bound to `maacp_home` and ephemeral port 0."""
    return Settings.load(
        data_dir=maacp_home,
        env={},
        cli_overrides={"daemon.port": 0, "daemon.log_level": "DEBUG"},
    )


@pytest.fixture
def test_db(maacp_paths: Paths) -> Iterator[Database]:
    """Provide a migrated SQLite WAL database under `maacp_paths`."""
    db = Database(maacp_paths.db_file)
    try:
        yield db
    finally:
        db.close()


@pytest.fixture
def ref_store(test_db: Database, maacp_paths: Paths) -> RefStore:
    """Provide a `RefStore` backed by `test_db` and temporary `BlobStore`."""
    return RefStore(test_db, BlobStore(maacp_paths.blobs_dir))


@pytest.fixture
def fake_scenario_loader() -> FakeScenarioLoader:
    """Provide the default JSONL `FakeScenarioLoader` for worker/task tests."""
    return JsonlFakeScenarioLoader()
