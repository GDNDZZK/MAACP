# SPDX-License-Identifier: AGPL-3.0-only
"""VideoRecognition (视频识别作业) TaskSpec and EventParser.

Strictly aligned with MCP_SPEC.md §5.1–§5.3 and verification item V5.
"""

from __future__ import annotations

import copy
import json
from collections.abc import Mapping
from functools import lru_cache
from pathlib import Path
from typing import Any, ClassVar

from maacp.copilot.validate import CopilotValidator
from maacp.core.enums import AsstMsg
from maacp.errors import ErrorCode, MaacpError
from maacp.paths import Paths
from maacp.tasks.base import (
    EventParser,
    PrepareContext,
    PreparedTask,
    SemanticEvent,
    TaskSpec,
    TaskType,
)
from maacp.tasks.copilot import run_coro_sync

_SCHEMA_PATH = Path(__file__).resolve().parent / "schemas" / "VideoRecognition.json"

ALLOWED_VIDEO_EXTENSIONS: frozenset[str] = frozenset(
    {".mp4", ".mkv", ".avi", ".mov", ".flv", ".webm"}
)


@lru_cache(maxsize=1)
def _load_schema() -> dict[str, Any]:
    return json.loads(_SCHEMA_PATH.read_text(encoding="utf-8"))


def snapshot_json_files(scan_dir: Path) -> dict[str, int]:
    """Snapshot existing `*.json` files under `scan_dir` as `{resolved_path: mtime_ns}`."""
    snapshot: dict[str, int] = {}
    if not scan_dir.is_dir():
        return snapshot
    for candidate in scan_dir.rglob("*.json"):
        if not candidate.is_file():
            continue
        try:
            snapshot[str(candidate.resolve())] = candidate.stat().st_mtime_ns
        except OSError:
            continue
    return snapshot


def find_new_json_files(
    scan_dir: Path,
    existing_snapshot: Mapping[str, int] | None = None,
) -> list[Path]:
    """Return newly created or modified `*.json` files under `scan_dir`, newest first."""
    if not scan_dir.is_dir():
        return []
    baseline = dict(existing_snapshot) if existing_snapshot else {}
    discovered: list[tuple[int, Path]] = []
    for candidate in scan_dir.rglob("*.json"):
        if not candidate.is_file():
            continue
        try:
            resolved = str(candidate.resolve())
            mtime_ns = candidate.stat().st_mtime_ns
        except OSError:
            continue
        prev = baseline.get(resolved)
        if prev is None or mtime_ns > prev:
            discovered.append((mtime_ns, candidate))
    discovered.sort(key=lambda item: item[0], reverse=True)
    return [p for _, p in discovered]


def _extract_process_task(details: dict[str, Any]) -> tuple[str | None, int]:
    subtask = details.get("subtask") or details.get("class")
    inner = details.get("details")
    if subtask == "ProcessTask":
        if isinstance(inner, dict):
            task = inner.get("task")
            exec_times = inner.get("exec_times", 1)
            return (str(task) if isinstance(task, str) and task else None), int(exec_times or 1)
        task = details.get("task")
        exec_times = details.get("exec_times", 1)
        return (str(task) if isinstance(task, str) and task else None), int(exec_times or 1)
    if subtask is None and isinstance(inner, dict) and isinstance(inner.get("task"), str):
        return str(inner["task"]), int(inner.get("exec_times", 1) or 1)
    return None, 1


class VideoRecognitionEventParser(EventParser):
    """Stateful event parser for `VideoRecognition` runs."""

    def __init__(self) -> None:
        self._output_file: str | None = None
        self._copilot_ref: str | None = None
        self._frames_processed: int = 0

    def feed(self, msg: int, details: dict[str, Any], ts: str) -> list[SemanticEvent]:
        events: list[SemanticEvent] = []
        if msg == AsstMsg.SubTaskExtraInfo:
            what = str(details.get("what") or "")
            extra = details.get("details")
            extra_dict = extra if isinstance(extra, dict) else {}

            if what in {"VideoRecognition", "VideoRecognitionOutput", "CopilotOutput"}:
                raw_path = (
                    extra_dict.get("output_file")
                    or extra_dict.get("filename")
                    or extra_dict.get("path")
                    or details.get("filename")
                )
                if isinstance(raw_path, str) and raw_path.strip():
                    self._output_file = raw_path.strip()
                if isinstance(extra_dict.get("copilot_ref"), str):
                    self._copilot_ref = extra_dict["copilot_ref"]
                events.append(
                    SemanticEvent(
                        kind="video_recognition.output",
                        text=f"视频识别输出：{self._output_file or 'pending'}",
                        data=dict(extra_dict),
                        ts=ts,
                    )
                )
            elif what == "VideoRecognitionProgress":
                frames = extra_dict.get("frames") or extra_dict.get("frame")
                if isinstance(frames, int) and not isinstance(frames, bool):
                    self._frames_processed = max(self._frames_processed, frames)
                events.append(
                    SemanticEvent(
                        kind="video_recognition.progress",
                        text=f"视频识别进度：{self._frames_processed} 帧",
                        data=dict(extra_dict),
                        ts=ts,
                    )
                )
        elif msg == AsstMsg.SubTaskStart:
            task_name, exec_times = _extract_process_task(details)
            if task_name and task_name.startswith("VideoRecognition"):
                events.append(
                    SemanticEvent(
                        kind="step",
                        text=f"VideoRecognition: {task_name}",
                        data={"task": task_name, "exec_times": exec_times},
                        ts=ts,
                    )
                )
        return events

    def progress(self) -> dict[str, Any]:
        return {
            "frames_processed": self._frames_processed,
            "output_file": self._output_file,
        }

    def state(self) -> dict[str, Any]:
        return {
            "output_file": self._output_file,
            "copilot_ref": self._copilot_ref,
            "frames_processed": self._frames_processed,
        }


class VideoRecognitionTaskSpec(TaskSpec):
    """Specification for the `VideoRecognition` MaaCore task."""

    type: ClassVar[TaskType] = "VideoRecognition"
    title: ClassVar[str] = "视频识别作业"
    long_running: ClassVar[bool] = True
    summary_fields: ClassVar[tuple[str, ...]] = ("copilot_ref", "output_file")

    def schema(self) -> dict[str, Any]:
        return copy.deepcopy(_load_schema())

    def prepare(self, params: dict[str, Any], ctx: PrepareContext) -> PreparedTask:
        validated = self.validate(params)
        video_path = Path(str(validated["filename"]))
        if not video_path.is_file():
            raise MaacpError(
                ErrorCode.SCHEMA_INVALID,
                f"Video file not found: {video_path}",
                details={"filename": str(video_path)},
            )
        suffix = video_path.suffix.lower()
        if suffix not in ALLOWED_VIDEO_EXTENSIONS:
            raise MaacpError(
                ErrorCode.SCHEMA_INVALID,
                f"Unsupported video file extension '{suffix or '(none)'}'",
                details={
                    "filename": str(video_path),
                    "extension": suffix,
                    "allowed": sorted(ALLOWED_VIDEO_EXTENSIONS),
                },
            )

        scan_dir = ctx.paths.core_user_dir(ctx.instance_id)
        existing_snapshot = snapshot_json_files(scan_dir)

        ext_keys = set(self.maacp_extensions)
        core_params = {
            k: copy.deepcopy(v) for k, v in validated.items() if k not in ext_keys
        }
        return PreparedTask(
            core_type=self.type,
            core_params=core_params,
            effective_params=validated,
            warnings=self.warnings(validated),
            metadata={
                "scan_dir": str(scan_dir),
                "existing_json_files": existing_snapshot,
                "instance_id": ctx.instance_id,
            },
        )

    def scan_and_register_output(
        self,
        *,
        scan_dir: Path | None = None,
        existing_json_files: Mapping[str, int] | None = None,
        explicit_output_file: str | Path | None = None,
        refs: Any = None,
        paths: Paths | None = None,
    ) -> tuple[str | None, str | None]:
        """Scan for newly generated copilot JSON, validate via W7, and register `cop_` ref.

        Per verification item V5:
        - Main path: scan `core-user/<instance_id>/` for newly written `.json` files.
        - Fallback path: explicit `output_file` extracted from Core events/logs.
        """
        candidates: list[Path] = []
        if explicit_output_file is not None:
            explicit_path = Path(explicit_output_file)
            if explicit_path.is_file():
                candidates.append(explicit_path)
        if scan_dir is not None:
            for found in find_new_json_files(scan_dir, existing_json_files):
                if found not in candidates:
                    candidates.append(found)

        if not candidates:
            return None, str(explicit_output_file) if explicit_output_file is not None else None

        validator = CopilotValidator(refs=refs, paths=paths, allow_network=False)
        for candidate in candidates:
            result = run_coro_sync(
                validator.validate_detailed(
                    path=candidate,
                    kind="copilot",
                    register_ref=refs is not None,
                )
            )
            if result.valid:
                return result.copilot_ref, str(candidate)

        return None, str(candidates[0])

    def examples(self) -> list[dict[str, Any]]:
        return [
            {"filename": "/path/to/stage_recording.mp4"},
        ]

    def notes(self) -> list[str]:
        return [
            "filename 必须是本机已存在的视频文件，扩展名需为 mp4 / mkv / avi / mov / flv / webm。",
            (
                "运行结束后自动扫描 core-user/<instance_id>/ 下新增作业 JSON，"
                "经白名单校验后登记为 cop_ 引用。"
            ),
        ]

    def new_parser(self) -> EventParser:
        return VideoRecognitionEventParser()

    def summarize(
        self,
        parser_state: dict[str, Any],
        common: dict[str, Any],
    ) -> dict[str, Any]:
        copilot_ref: str | None = (
            str(parser_state["copilot_ref"])
            if isinstance(parser_state.get("copilot_ref"), str)
            else None
        )
        output_file: str | None = (
            str(parser_state["output_file"])
            if isinstance(parser_state.get("output_file"), str)
            else None
        )

        raw_meta = common.get("metadata")
        metadata: dict[str, Any] = raw_meta if isinstance(raw_meta, dict) else {}
        raw_scan_dir = common.get("scan_dir") or metadata.get("scan_dir")
        existing = common.get("existing_json_files") or metadata.get("existing_json_files")
        refs = common.get("refs")
        paths = common.get("paths") if isinstance(common.get("paths"), Paths) else None
        status = common.get("status")

        if copilot_ref is None and (status == "succeeded" or output_file is not None):
            scan_dir = Path(raw_scan_dir) if isinstance(raw_scan_dir, (str, Path)) else None
            if scan_dir is not None or output_file is not None:
                found_ref, found_file = self.scan_and_register_output(
                    scan_dir=scan_dir,
                    existing_json_files=existing if isinstance(existing, Mapping) else None,
                    explicit_output_file=output_file,
                    refs=refs,
                    paths=paths,
                )
                if found_ref is not None:
                    copilot_ref = found_ref
                if found_file is not None:
                    output_file = found_file

        return {
            "copilot_ref": copilot_ref,
            "output_file": output_file,
        }


__all__ = [
    "ALLOWED_VIDEO_EXTENSIONS",
    "VideoRecognitionEventParser",
    "VideoRecognitionTaskSpec",
    "find_new_json_files",
    "snapshot_json_files",
]
