# SPDX-License-Identifier: AGPL-3.0-only
"""Run persistence store (`events.jsonl`, `summary.json`, screenshots, SQLite `runs` table).

Strictly aligned with ARCHITECTURE.md §6.1, §9 and MCP_SPEC.md §5.2, §9:
- Per-run directory: `data/runs/<run_id>/`
  - `events.jsonl`       (raw `AsstMsg` + semantic events)
  - `summary.json`       (atomic write on completion/stop/fail/crash)
  - `params.json`        (sanitized effective parameters)
  - `screenshots/N.png`  (up to 5 auto-captured failure screenshots)
- SQLite `runs` table sync for fast indexing and history lookup.
- Retention cleanup honoring `runs.retain_count` and `runs.retain_days`.
"""

from __future__ import annotations

import json
import shutil
import sqlite3
import threading
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

from maacp.errors import ErrorCode, MaacpError
from maacp.paths import Paths
from maacp.runs.events import sanitize_params
from maacp.store.db import Database
from maacp.tasks.base import SemanticEvent
from maacp.util.atomic import atomic_write_bytes, atomic_write_json
from maacp.util.platform import format_iso_utc, parse_iso_utc, utc_now

MAX_FAILURE_SCREENSHOTS = 5
TERMINAL_RUN_STATES: frozenset[str] = frozenset({"succeeded", "failed", "stopped", "crashed"})


@dataclass(frozen=True, slots=True)
class RunRecord:
    """Metadata row stored in the SQLite `runs` table."""

    run_id: str
    instance_id: str
    type: str
    state: str
    started_at: str
    ended_at: str | None = None
    summary_path: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "run_id": self.run_id,
            "instance_id": self.instance_id,
            "type": self.type,
            "state": self.state,
            "started_at": self.started_at,
            "ended_at": self.ended_at,
            "summary_path": self.summary_path,
        }


def _row_to_run_record(row: sqlite3.Row) -> RunRecord:
    return RunRecord(
        run_id=str(row["run_id"]),
        instance_id=str(row["instance_id"]),
        type=str(row["type"]),
        state=str(row["state"]),
        started_at=str(row["started_at"]),
        ended_at=str(row["ended_at"]) if row["ended_at"] is not None else None,
        summary_path=str(row["summary_path"]) if row["summary_path"] is not None else None,
    )


class RunStore:
    """Disk + SQLite persistence layer for `RunManager`."""

    def __init__(self, db: Database, paths: Paths) -> None:
        self._db = db
        self._paths = paths
        self._io_lock = threading.RLock()
        self._paths.runs_dir.mkdir(parents=True, exist_ok=True)

    @property
    def db(self) -> Database:
        return self._db

    @property
    def paths(self) -> Paths:
        return self._paths

    def run_dir(self, run_id: str) -> Path:
        return self._paths.run_record_dir(run_id)

    def events_path(self, run_id: str) -> Path:
        return self.run_dir(run_id) / "events.jsonl"

    def summary_path(self, run_id: str) -> Path:
        return self.run_dir(run_id) / "summary.json"

    def params_path(self, run_id: str) -> Path:
        return self.run_dir(run_id) / "params.json"

    def screenshots_dir(self, run_id: str) -> Path:
        return self.run_dir(run_id) / "screenshots"

    def screenshot_path(self, run_id: str, index: int) -> Path:
        return self.screenshots_dir(run_id) / f"{index}.png"

    @staticmethod
    def screenshot_uri(run_id: str, index: int) -> str:
        return f"maa://run/{run_id}/screenshot/{index}"

    def create_run(
        self,
        *,
        run_id: str,
        instance_id: str,
        task_type: str,
        started_at: str,
        params: Mapping[str, Any],
    ) -> RunRecord:
        """Create run directory, write initial `params.json`, and insert into SQLite `runs`."""
        rdir = self.run_dir(run_id)
        with self._io_lock:
            rdir.mkdir(parents=True, exist_ok=True)
            atomic_write_json(self.params_path(run_id), sanitize_params(params))
            self.events_path(run_id).touch(exist_ok=True)

        with self._db.transaction() as conn:
            conn.execute(
                """
                INSERT INTO runs (
                    run_id, instance_id, type, state, started_at, ended_at, summary_path
                )
                VALUES (?, ?, ?, ?, ?, NULL, NULL)
                ON CONFLICT(run_id) DO UPDATE SET
                    instance_id = excluded.instance_id,
                    type = excluded.type,
                    state = excluded.state,
                    started_at = excluded.started_at
                """,
                (run_id, instance_id, task_type, "running", started_at),
            )
        return RunRecord(
            run_id=run_id,
            instance_id=instance_id,
            type=task_type,
            state="running",
            started_at=started_at,
        )

    def update_params(self, run_id: str, params: Mapping[str, Any]) -> None:
        """Atomically overwrite `params.json` with updated sanitized parameters."""
        with self._io_lock:
            atomic_write_json(self.params_path(run_id), sanitize_params(params))

    def append_raw_event(
        self,
        run_id: str,
        *,
        raw_seq: int,
        ts: str,
        msg: int,
        details: Mapping[str, Any],
    ) -> None:
        """Append a raw `AsstMsg` entry to `events.jsonl`."""
        entry = {
            "record_type": "raw",
            "seq": raw_seq,
            "ts": ts,
            "msg": int(msg),
            "details": dict(details),
        }
        self._append_jsonl(run_id, entry)

    def append_semantic_event(self, run_id: str, event: SemanticEvent) -> None:
        """Append a semantic event entry to `events.jsonl`."""
        entry = {
            "record_type": "semantic",
            **event.to_dict(),
        }
        self._append_jsonl(run_id, entry)

    def _append_jsonl(self, run_id: str, entry: dict[str, Any]) -> None:
        line = json.dumps(entry, ensure_ascii=False, separators=(",", ":")) + "\n"
        path = self.events_path(run_id)
        with self._io_lock:
            path.parent.mkdir(parents=True, exist_ok=True)
            with path.open("a", encoding="utf-8") as fh:
                fh.write(line)
                fh.flush()

    def save_screenshot(
        self,
        run_id: str,
        index: int,
        png_bytes: bytes,
    ) -> tuple[Path, str]:
        """Persist a failure screenshot PNG and return `(file_path, resource_uri)`."""
        if index < 0 or index >= MAX_FAILURE_SCREENSHOTS:
            raise MaacpError(
                ErrorCode.INTERNAL,
                f"Screenshot index {index} out of allowed range 0..{MAX_FAILURE_SCREENSHOTS - 1}",
                details={"run_id": run_id, "index": index},
            )
        target = self.screenshot_path(run_id, index)
        with self._io_lock:
            atomic_write_bytes(target, png_bytes)
        return target, self.screenshot_uri(run_id, index)

    def read_screenshot(self, run_id: str, index: int) -> bytes:
        """Read PNG bytes for a persisted failure screenshot."""
        self.get_record(run_id)  # Ensure run exists -> RUN_NOT_FOUND
        if index < 0:
            raise MaacpError(
                ErrorCode.REF_NOT_FOUND,
                f"Screenshot index {index} not found for run {run_id}",
                details={"run_id": run_id, "index": index},
            )
        path = self.screenshot_path(run_id, index)
        if not path.is_file():
            raise MaacpError(
                ErrorCode.REF_NOT_FOUND,
                f"Screenshot #{index} not found for run {run_id}",
                details={"run_id": run_id, "index": index},
            )
        return path.read_bytes()

    def finalize_run(
        self,
        *,
        run_id: str,
        state: str,
        ended_at: str,
        summary: dict[str, Any],
    ) -> Path:
        """Atomically persist `summary.json` and update the SQLite `runs` row."""
        spath = self.summary_path(run_id)
        with self._io_lock:
            atomic_write_json(spath, summary)

        with self._db.transaction() as conn:
            conn.execute(
                """
                UPDATE runs
                SET state = ?, ended_at = ?, summary_path = ?
                WHERE run_id = ?
                """,
                (state, ended_at, str(spath), run_id),
            )
        return spath

    def get_record(self, run_id: str) -> RunRecord:
        """Fetch a `RunRecord` from SQLite or raise `RUN_NOT_FOUND`."""
        row = self._db.fetchone("SELECT * FROM runs WHERE run_id = ?", (run_id,))
        if row is None:
            raise MaacpError(
                ErrorCode.RUN_NOT_FOUND,
                f"Run not found: {run_id}",
                details={"run_id": run_id},
            )
        return _row_to_run_record(row)

    def load_summary(self, run_id: str) -> dict[str, Any] | None:
        """Load `summary.json` for `run_id`, or return `None` if not yet written."""
        record = self.get_record(run_id)
        path = Path(record.summary_path) if record.summary_path else self.summary_path(run_id)
        if not path.is_file():
            return None
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return None
        return data if isinstance(data, dict) else None

    def load_params(self, run_id: str) -> dict[str, Any]:
        """Load persisted `params.json` for `run_id`."""
        path = self.params_path(run_id)
        if not path.is_file():
            return {}
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return {}
        return data if isinstance(data, dict) else {}

    def list_runs(
        self,
        *,
        instance_id: str | None = None,
        limit: int = 50,
        offset: int = 0,
    ) -> list[RunRecord]:
        """List runs newest-first."""
        if instance_id is not None:
            rows = self._db.fetchall(
                """
                SELECT * FROM runs
                WHERE instance_id = ?
                ORDER BY started_at DESC, run_id DESC
                LIMIT ? OFFSET ?
                """,
                (instance_id, limit, offset),
            )
        else:
            rows = self._db.fetchall(
                """
                SELECT * FROM runs
                ORDER BY started_at DESC, run_id DESC
                LIMIT ? OFFSET ?
                """,
                (limit, offset),
            )
        return [_row_to_run_record(r) for r in rows]

    def load_events(
        self,
        run_id: str,
        *,
        since: int = 0,
        raw: bool = False,
    ) -> list[dict[str, Any]]:
        """Load semantic or raw events from `events.jsonl` with `seq >= since`."""
        self.get_record(run_id)
        path = self.events_path(run_id)
        if not path.is_file():
            return []

        want_type = "raw" if raw else "semantic"
        min_seq = max(1, since)
        by_seq: dict[int, dict[str, Any]] = {}
        ordered_seqs: list[int] = []

        with self._io_lock:
            lines = path.read_text(encoding="utf-8").splitlines()

        for line in lines:
            stripped = line.strip()
            if not stripped:
                continue
            try:
                obj = json.loads(stripped)
            except json.JSONDecodeError:
                continue
            if not isinstance(obj, dict):
                continue
            rec_type = obj.get("record_type")
            if rec_type != want_type:
                continue
            seq_val = obj.get("seq", 0)
            if not isinstance(seq_val, int) or seq_val < min_seq:
                continue
            clean = {k: v for k, v in obj.items() if k != "record_type"}
            if seq_val not in by_seq:
                ordered_seqs.append(seq_val)
            by_seq[seq_val] = clean

        return [by_seq[s] for s in ordered_seqs]

    def read_events(
        self,
        run_id: str,
        *,
        since: int = 0,
        raw: bool = False,
    ) -> str:
        """Return NDJSON string for `maa://run/{run_id}/events{?since,raw}`."""
        items = self.load_events(run_id, since=since, raw=raw)
        if not items:
            return ""
        return "\n".join(
            json.dumps(item, ensure_ascii=False, separators=(",", ":")) for item in items
        ) + "\n"

    def read_log(self, run_id: str, *, max_lines: int = 400) -> str:
        """Extract worker and MaaCore log excerpts associated with `run_id`."""
        record = self.get_record(run_id)
        sections: list[str] = []

        worker_log = self._paths.worker_log(record.instance_id)
        if worker_log.is_file():
            tail = self._tail_file(worker_log, max_lines=max_lines // 2)
            if tail:
                sections.append(f"=== worker-{record.instance_id}.log ===\n{tail}")

        core_log = self._paths.core_asst_log(record.instance_id)
        if core_log.is_file():
            tail = self._tail_file(core_log, max_lines=max_lines // 2)
            if tail:
                sections.append(f"=== core-user/{record.instance_id}/debug/asst.log ===\n{tail}")

        if not sections:
            return (
                f"# No worker/core logs available for run {run_id} "
                f"(instance {record.instance_id})\n"
            )
        return "\n\n".join(sections) + "\n"

    @staticmethod
    def _tail_file(path: Path, *, max_lines: int) -> str:
        try:
            text = path.read_text(encoding="utf-8", errors="replace")
        except OSError:
            return ""
        lines = text.splitlines()
        if len(lines) > max_lines:
            lines = lines[-max_lines:]
        return "\n".join(lines)

    def delete_run(self, run_id: str) -> bool:
        """Delete a single run from SQLite and remove its directory on disk."""
        row = self._db.fetchone("SELECT run_id FROM runs WHERE run_id = ?", (run_id,))
        with self._db.transaction() as conn:
            conn.execute("DELETE FROM runs WHERE run_id = ?", (run_id,))
        rdir = self.run_dir(run_id)
        if rdir.exists():
            shutil.rmtree(rdir, ignore_errors=True)
        return row is not None

    def cleanup(
        self,
        *,
        retain_count: int = 200,
        retain_days: int = 7,
        now: datetime | None = None,
    ) -> int:
        """Delete terminal runs older than `retain_days` or exceeding `retain_count`.

        Active (`running`) runs are never pruned.
        Returns the number of pruned runs.
        """
        current = now or utc_now()
        cutoff_dt = current - timedelta(days=max(1, retain_days))
        cutoff_iso = format_iso_utc(cutoff_dt, timespec="milliseconds")

        rows = self._db.fetchall(
            """
            SELECT run_id, state, started_at, ended_at
            FROM runs
            WHERE state != 'running'
            ORDER BY started_at DESC, run_id DESC
            """
        )

        to_delete: list[str] = []
        kept_count = 0
        for row in rows:
            run_id = str(row["run_id"])
            ref_ts = str(row["ended_at"] or row["started_at"])
            is_expired = False
            try:
                is_expired = parse_iso_utc(ref_ts) <= cutoff_dt
            except ValueError:
                is_expired = ref_ts <= cutoff_iso

            if is_expired or kept_count >= max(1, retain_count):
                to_delete.append(run_id)
            else:
                kept_count += 1

        if not to_delete:
            return 0

        with self._db.transaction() as conn:
            conn.executemany("DELETE FROM runs WHERE run_id = ?", [(rid,) for rid in to_delete])

        for rid in to_delete:
            rdir = self.run_dir(rid)
            if rdir.exists():
                shutil.rmtree(rdir, ignore_errors=True)

        return len(to_delete)


__all__ = [
    "MAX_FAILURE_SCREENSHOTS",
    "TERMINAL_RUN_STATES",
    "RunRecord",
    "RunStore",
]
