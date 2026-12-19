# SPDX-License-Identifier: AGPL-3.0-only
"""Common MaaCore `AsstMsg` -> `SemanticEvent` mapping and duplicate compression.

Strictly aligned with MCP_SPEC.md §5.2 & §5.3:
- Converts raw `AsstMsg` callbacks into canonical semantic events
  (`chain.start`, `chain.done`, `chain.stopped`, `chain.error`, `chain.info`,
  `subtask.error`, `unknown_task`, `limit.exceeded`, `step`, `connection`,
  `all_completed`, `screenshot`, `info`).
- Tracks common run summary metrics (`process_counts`, `errors`,
  `exceeded_limits`, `screenshots`, `taskchain`, `task_id`).
- Ordinary `ProcessTask` Start/Completed callbacks do not emit semantic events;
  they are counted once in `process_counts` (unless matching a key-task prefix).
- Compresses consecutive duplicate semantic events while preserving lossless
  non-compressible events (terminal events, drops, results, screenshots).
"""

from __future__ import annotations

import json
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any

from maacp.core.enums import AsstMsg
from maacp.tasks.base import SemanticEvent
from maacp.tasks.key_tasks import matches_any_prefix

MAX_INFO_DETAILS_BYTES = 2048

SENSITIVE_PARAM_FRAGMENTS: tuple[str, ...] = (
    "password",
    "passwd",
    "secret",
    "token",
    "cdk",
    "api_key",
    "apikey",
    "authorization",
    "cookie",
)

# Events that MUST NOT be folded even if two consecutive payloads look identical.
NON_COMPRESSIBLE_KINDS: frozenset[str] = frozenset(
    {
        "chain.start",
        "chain.done",
        "chain.stopped",
        "chain.error",
        "all_completed",
        "screenshot",
        "fight.drops",
        "recruit.result",
        "recruit.tags",
        "copilot.action",
    }
)

CONNECTION_FATAL_WHATS: frozenset[str] = frozenset(
    {
        "Disconnect",
        "ScreencapFailed",
        "ResolutionChanged",
        "ConnectFailed",
        "UnsupportedResolution",
    }
)

OOM_OR_GPU_KEYWORDS: tuple[str, ...] = ("OutOfMemory", "GpuDeviceRemoved")


def sanitize_params(params: Mapping[str, Any]) -> dict[str, Any]:
    """Return a deep-copied dict with sensitive parameter values masked as `***`."""
    sanitized: dict[str, Any] = {}
    for key, value in params.items():
        lower_key = str(key).lower()
        if any(frag in lower_key for frag in SENSITIVE_PARAM_FRAGMENTS):
            sanitized[str(key)] = "***" if value not in (None, "") else value
        elif isinstance(value, Mapping):
            sanitized[str(key)] = sanitize_params(value)
        elif isinstance(value, list):
            sanitized[str(key)] = [
                sanitize_params(item) if isinstance(item, Mapping) else item
                for item in value
            ]
        else:
            sanitized[str(key)] = value
    return sanitized


def truncate_json_value(value: Any, max_bytes: int = MAX_INFO_DETAILS_BYTES) -> Any:
    """Truncate a JSON-serializable object if its UTF-8 encoding exceeds `max_bytes`."""
    try:
        encoded = json.dumps(value, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    except (TypeError, ValueError):
        encoded = repr(value).encode("utf-8", errors="replace")
    if len(encoded) <= max_bytes:
        return value
    preview = encoded[: max(0, max_bytes - 32)].decode("utf-8", errors="ignore")
    return {"_truncated": True, "bytes": len(encoded), "preview": preview + "…"}


def extract_process_task_info(details: Mapping[str, Any]) -> tuple[str | None, int | None]:
    """Extract `(task_name, exec_times)` from a `ProcessTask` SubTask callback."""
    subtask = str(details.get("subtask") or "")
    cls_name = str(details.get("class") or "")
    inner = details.get("details")
    inner_dict = inner if isinstance(inner, Mapping) else {}

    is_process = subtask == "ProcessTask" or cls_name == "ProcessTask"
    if not is_process and "task" not in inner_dict:
        return None, None

    raw_task = inner_dict.get("task") or details.get("task")
    if not isinstance(raw_task, str) or not raw_task.strip():
        return None, None

    raw_times = inner_dict.get("exec_times", details.get("exec_times"))
    exec_times: int | None = None
    if isinstance(raw_times, int) and not isinstance(raw_times, bool):
        exec_times = raw_times
    return raw_task.strip(), exec_times


@dataclass(slots=True)
class CommonEventState:
    """Mutable per-run accumulator backing `summary.common` (MCP_SPEC.md §5.3)."""

    taskchain: str = ""
    task_id: int | None = None
    errors: list[dict[str, Any]] = field(default_factory=list)
    exceeded_limits: list[dict[str, Any]] = field(default_factory=list)
    process_counts: dict[str, int] = field(default_factory=dict)
    screenshots: list[str] = field(default_factory=list)
    terminal_status: str | None = None
    all_completed: bool = False
    connection_lost_reason: str | None = None
    _active_process_tasks: list[str] = field(default_factory=list)

    def record_process_start(self, task_name: str) -> int:
        """Count a `ProcessTask` start so matching Completed is not double-counted."""
        count = self.process_counts.get(task_name, 0) + 1
        self.process_counts[task_name] = count
        self._active_process_tasks.append(task_name)
        return count

    def record_process_completed(self, task_name: str) -> None:
        """Close a started `ProcessTask`, or count it once if no Start was seen."""
        for idx in range(len(self._active_process_tasks) - 1, -1, -1):
            if self._active_process_tasks[idx] == task_name:
                self._active_process_tasks.pop(idx)
                return
        self.process_counts[task_name] = self.process_counts.get(task_name, 0) + 1

    def record_error(
        self,
        *,
        kind: str,
        message: str,
        subtask: str | None = None,
        what: str | None = None,
        hint: str | None = None,
    ) -> dict[str, Any]:
        entry: dict[str, Any] = {
            "kind": kind,
            "subtask": subtask,
            "what": what,
            "message": message,
        }
        if hint is not None:
            entry["hint"] = hint
        self.errors.append(entry)
        return entry

    def record_exceeded_limit(
        self,
        *,
        task: str,
        max_times: int | None,
        exec_times: int | None = None,
    ) -> dict[str, Any]:
        entry: dict[str, Any] = {"task": task, "max_times": max_times}
        if exec_times is not None:
            entry["exec_times"] = exec_times
        self.exceeded_limits.append(entry)
        return entry

    def build_common_summary(
        self,
        *,
        status: str,
        started_at: str,
        ended_at: str | None,
        duration_s: float,
        params: Mapping[str, Any],
    ) -> dict[str, Any]:
        """Serialize `summary.common` conforming to MCP_SPEC.md §5.3."""
        return {
            "status": status,
            "started_at": started_at,
            "ended_at": ended_at,
            "duration_s": round(max(0.0, duration_s), 3),
            "taskchain": self.taskchain,
            "task_id": self.task_id,
            "errors": [dict(err) for err in self.errors],
            "exceeded_limits": [dict(lim) for lim in self.exceeded_limits],
            "process_counts": dict(self.process_counts),
            "screenshots": list(self.screenshots),
            "params": sanitize_params(params),
        }


def _extract_error_hint(text: str) -> str | None:
    if any(kw in text for kw in OOM_OR_GPU_KEYWORDS):
        return "检测到内存耗尽或 GPU 设备异常，需重启 worker"
    return None


def map_common_event(
    msg: int,
    details: dict[str, Any],
    ts: str,
    *,
    common_state: CommonEventState | None = None,
    key_task_prefixes: Sequence[str] = (),
    task_handled_extra: bool = False,
) -> list[SemanticEvent]:
    """Map a single raw `AsstMsg` callback to common `SemanticEvent` objects.

    Updates `common_state` in place when provided.
    """
    if msg == int(AsstMsg.ReportRequest):
        return []

    if common_state is not None:
        raw_chain = details.get("taskchain")
        if isinstance(raw_chain, str) and raw_chain and not common_state.taskchain:
            common_state.taskchain = raw_chain
        raw_tid = details.get("taskid")
        if (
            isinstance(raw_tid, int)
            and not isinstance(raw_tid, bool)
            and common_state.task_id is None
        ):
            common_state.task_id = raw_tid

    # 1. Fatal core errors (InternalError / InitFailed)
    if msg in (int(AsstMsg.InternalError), int(AsstMsg.InitFailed)):
        label = "InitFailed" if msg == int(AsstMsg.InitFailed) else "InternalError"
        err_msg = str(details.get("error") or details.get("why") or details.get("message") or label)
        hint = _extract_error_hint(err_msg)
        data: dict[str, Any] = {"error": err_msg, "what": label}
        if hint is not None:
            data["hint"] = hint
        if common_state is not None:
            common_state.terminal_status = "failed"
            common_state.record_error(
                kind="chain.error",
                subtask=None,
                what=label,
                message=err_msg,
                hint=hint,
            )
        return [SemanticEvent(kind="chain.error", text=f"Core 错误：{err_msg}", data=data, ts=ts)]

    # 2. ConnectionInfo
    if msg == int(AsstMsg.ConnectionInfo):
        what = str(details.get("what") or "")
        why = str(details.get("why") or details.get("reason") or "")
        inner = details.get("details")
        inner_val = truncate_json_value(inner) if inner is not None else {}
        data = {"what": what, "why": why, "details": inner_val}
        text = f"连接事件：{what}" + (f"（{why}）" if why else "")
        if common_state is not None and what in CONNECTION_FATAL_WHATS:
            common_state.connection_lost_reason = what
            common_state.terminal_status = "failed"
            common_state.record_error(
                kind="connection",
                subtask=None,
                what=what,
                message=why or what,
            )
        return [SemanticEvent(kind="connection", text=text, data=data, ts=ts)]

    # 3. AllTasksCompleted
    if msg == int(AsstMsg.AllTasksCompleted):
        if common_state is not None:
            common_state.all_completed = True
        taskchain = str(
            details.get("taskchain") or (common_state.taskchain if common_state else "")
        )
        taskid = details.get("taskid", common_state.task_id if common_state else None)
        return [
            SemanticEvent(
                kind="all_completed",
                text=f"全部任务完成：{taskchain}" if taskchain else "全部任务完成",
                data={"taskchain": taskchain, "taskid": taskid},
                ts=ts,
            )
        ]

    # 4. TaskChainStart / Completed / Stopped / Error / ExtraInfo
    if msg == int(AsstMsg.TaskChainStart):
        taskchain = str(details.get("taskchain") or "")
        taskid = details.get("taskid")
        if common_state is not None and taskchain:
            common_state.taskchain = taskchain
        return [
            SemanticEvent(
                kind="chain.start",
                text=f"开始任务链：{taskchain}" if taskchain else "开始任务链",
                data={"taskchain": taskchain, "taskid": taskid},
                ts=ts,
            )
        ]

    if msg == int(AsstMsg.TaskChainCompleted):
        taskchain = str(details.get("taskchain") or "")
        taskid = details.get("taskid")
        if common_state is not None and common_state.terminal_status is None:
            common_state.terminal_status = "succeeded"
        return [
            SemanticEvent(
                kind="chain.done",
                text=f"任务链完成：{taskchain}" if taskchain else "任务链完成",
                data={"taskchain": taskchain, "taskid": taskid},
                ts=ts,
            )
        ]

    if msg == int(AsstMsg.TaskChainStopped):
        taskchain = str(details.get("taskchain") or "")
        taskid = details.get("taskid")
        if common_state is not None:
            common_state.terminal_status = "stopped"
        return [
            SemanticEvent(
                kind="chain.stopped",
                text=f"任务链已停止：{taskchain}" if taskchain else "任务链已停止",
                data={"taskchain": taskchain, "taskid": taskid},
                ts=ts,
            )
        ]

    if msg == int(AsstMsg.TaskChainError):
        err = str(
            details.get("error")
            or details.get("why")
            or details.get("what")
            or details.get("message")
            or "TaskChainError"
        )
        hint = _extract_error_hint(err)
        data = {"error": err}
        if hint is not None:
            data["hint"] = hint
        if common_state is not None:
            common_state.terminal_status = "failed"
            common_state.record_error(
                kind="chain.error",
                subtask=None,
                what=str(details.get("what") or "TaskChainError"),
                message=err,
                hint=hint,
            )
        return [SemanticEvent(kind="chain.error", text=f"任务链错误：{err}", data=data, ts=ts)]

    if msg == int(AsstMsg.TaskChainExtraInfo):
        what = str(details.get("what") or "")
        why = str(details.get("why") or "")
        data = {"what": what, "why": why}
        if "node_cost" in details:
            data["node_cost"] = details["node_cost"]
        elif isinstance(details.get("details"), Mapping) and "node_cost" in details["details"]:
            data["node_cost"] = details["details"]["node_cost"]
        text = f"任务链信息：{what}" + (f"（{why}）" if why else "")
        return [SemanticEvent(kind="chain.info", text=text, data=data, ts=ts)]

    # 5. SubTaskError (including UnknownTask)
    if msg == int(AsstMsg.SubTaskError):
        subtask = str(details.get("subtask") or "")
        cls_name = str(details.get("class") or "")
        what = str(details.get("what") or "")
        inner = details.get("details")
        inner_dict = inner if isinstance(inner, Mapping) else {}
        if not what and isinstance(inner_dict.get("what"), str):
            what = str(inner_dict["what"])

        if what == "UnknownTask" or subtask == "UnknownTask":
            raw_tasks = inner_dict.get("tasks") or details.get("tasks") or []
            tasks_list = (
                [str(t) for t in raw_tasks]
                if isinstance(raw_tasks, list)
                else ([str(raw_tasks)] if raw_tasks else [])
            )
            hint = "未知任务名，通常表示资源与 Core 版本不匹配，请检查 maa_update"
            msg_text = f"未知任务：{', '.join(tasks_list)}" if tasks_list else "未知任务"
            if common_state is not None:
                common_state.record_error(
                    kind="unknown_task",
                    subtask=subtask or "UnknownTask",
                    what="UnknownTask",
                    message=msg_text,
                    hint=hint,
                )
            return [
                SemanticEvent(
                    kind="unknown_task",
                    text=msg_text,
                    data={"tasks": tasks_list, "hint": hint},
                    ts=ts,
                )
            ]

        err_reason = str(
            inner_dict.get("why")
            or inner_dict.get("message")
            or details.get("why")
            or details.get("message")
            or what
            or subtask
            or "SubTaskError"
        )
        data = {
            "subtask": subtask,
            "class": cls_name,
            "details": truncate_json_value(inner if inner is not None else {}),
        }
        if what:
            data["what"] = what
        if common_state is not None:
            common_state.record_error(
                kind="subtask.error",
                subtask=subtask or cls_name or None,
                what=what or None,
                message=err_reason,
            )
        return [
            SemanticEvent(
                kind="subtask.error",
                text=f"子任务错误（{subtask or cls_name or 'unknown'}）：{err_reason}",
                data=data,
                ts=ts,
            )
        ]

    # 6. SubTaskStart (ProcessTask counting + key-task step emission)
    if msg == int(AsstMsg.SubTaskStart):
        task_name, exec_times = extract_process_task_info(details)
        if task_name is not None:
            count = (
                common_state.record_process_start(task_name)
                if common_state is not None
                else (exec_times or 1)
            )
            if key_task_prefixes and matches_any_prefix(task_name, key_task_prefixes):
                effective_times = exec_times if exec_times is not None else count
                return [
                    SemanticEvent(
                        kind="step",
                        text=f"步骤：{task_name}（第 {effective_times} 次）",
                        data={"task": task_name, "exec_times": effective_times},
                        ts=ts,
                    )
                ]
        return []

    # 7. SubTaskCompleted (ProcessTask counting without emitting noisy events)
    if msg == int(AsstMsg.SubTaskCompleted):
        task_name, _ = extract_process_task_info(details)
        if task_name is not None and common_state is not None:
            common_state.record_process_completed(task_name)
        return []

    # 8. SubTaskStopped
    if msg == int(AsstMsg.SubTaskStopped):
        return []

    # 9. SubTaskExtraInfo (ExceededLimit or generic info fallback)
    if msg == int(AsstMsg.SubTaskExtraInfo):
        what = str(details.get("what") or "")
        inner = details.get("details")
        inner_dict = inner if isinstance(inner, Mapping) else {}

        if what == "ExceededLimit":
            task_name = str(inner_dict.get("task") or details.get("task") or "")
            exec_times_val = inner_dict.get("exec_times", details.get("exec_times"))
            max_times_val = inner_dict.get("max_times", details.get("max_times"))
            exec_times_int = (
                int(exec_times_val)
                if isinstance(exec_times_val, (int, float))
                and not isinstance(exec_times_val, bool)
                else None
            )
            max_times_int = (
                int(max_times_val)
                if isinstance(max_times_val, (int, float))
                and not isinstance(max_times_val, bool)
                else None
            )
            if common_state is not None:
                common_state.record_exceeded_limit(
                    task=task_name,
                    max_times=max_times_int,
                    exec_times=exec_times_int,
                )
            return [
                SemanticEvent(
                    kind="limit.exceeded",
                    text=f"任务达到次数上限：{task_name}（{exec_times_int}/{max_times_int}）",
                    data={
                        "task": task_name,
                        "exec_times": exec_times_int,
                        "max_times": max_times_int,
                    },
                    ts=ts,
                )
            ]

        if task_handled_extra:
            return []

        truncated = truncate_json_value(inner if inner is not None else details)
        return [
            SemanticEvent(
                kind="info",
                text=f"信息：{what}" if what else "信息",
                data={"what": what, "details": truncated},
                ts=ts,
            )
        ]

    return []


def _compression_key(event: SemanticEvent) -> tuple[str, str, str]:
    """Compute a deterministic key for detecting consecutive duplicate events."""
    clean_data = {k: v for k, v in event.data.items() if k != "repeat_count"}
    try:
        data_key = json.dumps(clean_data, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    except (TypeError, ValueError):
        data_key = repr(clean_data)
    return (event.kind, event.text, data_key)


class EventCompressor:
    """Incremental consecutive-duplicate semantic event compressor.

    - Assigns strictly monotonic 1-based `seq` numbers to newly emitted events.
    - When a compressible event matches the immediately preceding event's
      `(kind, text, data)`, folds it into the preceding entry by incrementing
      `data["repeat_count"]` and updating `ts` instead of emitting a duplicate.
    """

    def __init__(self) -> None:
        self._events: list[SemanticEvent] = []
        self._last_key: tuple[str, str, str] | None = None
        self._last_count: int = 0
        self._next_seq: int = 1

    @property
    def events(self) -> list[SemanticEvent]:
        return list(self._events)

    @property
    def next_seq(self) -> int:
        return self._next_seq

    def push(self, event: SemanticEvent) -> tuple[SemanticEvent, bool]:
        """Push an event; returns `(stored_event, is_new_event)`."""
        compressible = event.kind not in NON_COMPRESSIBLE_KINDS
        key = _compression_key(event)

        if compressible and self._events and self._last_key == key:
            prev = self._events[-1]
            self._last_count += 1
            merged_data = dict(prev.data)
            merged_data["repeat_count"] = self._last_count
            updated = SemanticEvent(
                kind=prev.kind,
                text=prev.text,
                data=merged_data,
                seq=prev.seq,
                ts=event.ts or prev.ts,
            )
            self._events[-1] = updated
            return updated, False

        assigned = SemanticEvent(
            kind=event.kind,
            text=event.text,
            data=dict(event.data),
            seq=self._next_seq,
            ts=event.ts,
        )
        self._next_seq += 1
        self._events.append(assigned)
        self._last_key = key if compressible else None
        self._last_count = 1
        return assigned, True

    def slice_since(
        self,
        since_seq: int = 0,
        *,
        max_events: int = 50,
    ) -> tuple[list[dict[str, Any]], int, bool]:
        """Return `(event_dicts, next_seq, truncated)` for events with `seq >= since_seq`."""
        min_seq = max(1, since_seq)
        matching = [ev for ev in self._events if ev.seq >= min_seq]
        truncated = len(matching) > max_events
        selected = matching[:max_events]
        cursor = selected[-1].seq + 1 if selected else max(min_seq, self._next_seq)
        return [ev.to_dict() for ev in selected], cursor, truncated


def compress_semantic_events(events: Sequence[SemanticEvent]) -> list[SemanticEvent]:
    """Pure helper: compress consecutive duplicate semantic events."""
    compressor = EventCompressor()
    for ev in events:
        compressor.push(ev)
    return compressor.events


__all__ = [
    "CONNECTION_FATAL_WHATS",
    "MAX_INFO_DETAILS_BYTES",
    "NON_COMPRESSIBLE_KINDS",
    "CommonEventState",
    "EventCompressor",
    "compress_semantic_events",
    "extract_process_task_info",
    "map_common_event",
    "sanitize_params",
    "truncate_json_value",
]
