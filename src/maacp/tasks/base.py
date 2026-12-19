# SPDX-License-Identifier: AGPL-3.0-only
"""TaskSpec abstract base class, EventParser, PreparedTask, and TaskRegistry protocol.

Covers all 20 MaaCore release task types per ARCHITECTURE.md §0 and MCP_SPEC.md §5.
"""

from __future__ import annotations

import copy
from abc import ABC, abstractmethod
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, ClassVar, Literal, Protocol, runtime_checkable

from jsonschema import Draft202012Validator

from maacp.config import Settings
from maacp.errors import ErrorCode, MaacpError, WarningDict
from maacp.paths import Paths
from maacp.tasks.policy import check_report_warnings, make_unknown_param_warning

TaskType = Literal[
    "StartUp",
    "CloseDown",
    "Fight",
    "Recruit",
    "Infrast",
    "Mall",
    "Award",
    "Roguelike",
    "Reclamation",
    "Copilot",
    "SSSCopilot",
    "ParadoxCopilot",
    "Depot",
    "OperBox",
    "Custom",
    "SingleStep",
    "VideoRecognition",
    "SwitchTheme",
    "OperProgress",
    "StrongholdProtocol",
]

ALL_TASK_TYPES: tuple[TaskType, ...] = (
    "StartUp",
    "CloseDown",
    "Fight",
    "Recruit",
    "Infrast",
    "Mall",
    "Award",
    "Roguelike",
    "Reclamation",
    "Copilot",
    "SSSCopilot",
    "ParadoxCopilot",
    "Depot",
    "OperBox",
    "Custom",
    "SingleStep",
    "VideoRecognition",
    "SwitchTheme",
    "OperProgress",
    "StrongholdProtocol",
)


@dataclass(frozen=True, slots=True)
class SemanticEvent:
    """Normalized high-level event derived from raw MaaCore `AsstMsg` callbacks."""

    kind: str
    text: str
    data: dict[str, Any] = field(default_factory=dict)
    seq: int = 0
    ts: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "seq": self.seq,
            "ts": self.ts,
            "kind": self.kind,
            "text": self.text,
            "data": self.data,
        }


@dataclass(slots=True)
class PrepareContext:
    """Dependency context passed into `TaskSpec.prepare(params, ctx)`."""

    instance_id: str
    paths: Paths
    settings: Settings
    refs: Any  # RefStore
    device_uuid: str | None = None
    core_version: str | None = None
    services: Any = None

    @property
    def files_dir(self) -> Path:
        return self.paths.files_dir


@dataclass(slots=True)
class PreparedTask:
    """Output of `TaskSpec.prepare`, ready for dispatch to a worker."""

    core_type: str
    core_params: dict[str, Any]
    effective_params: dict[str, Any]
    warnings: list[WarningDict] = field(default_factory=list)
    temp_files: list[Path] = field(default_factory=list)
    metadata: dict[str, Any] = field(default_factory=dict)


class EventParser(ABC):
    """Stateful per-run parser turning `AsstMsg` callbacks into semantic events & state."""

    @abstractmethod
    def feed(self, msg: int, details: dict[str, Any], ts: str) -> list[SemanticEvent]:
        """Process a single `AsstMsg` callback and return zero or more semantic events."""

    def progress(self) -> dict[str, Any]:
        """Return a snapshot of partial progress while the run is active."""
        return {}

    @abstractmethod
    def state(self) -> dict[str, Any]:
        """Return accumulated task-specific state passed to `TaskSpec.summarize`."""


class TaskSpec(ABC):
    """Frozen specification contract implemented by each of the 20 MaaCore tasks."""

    type: ClassVar[TaskType]
    title: ClassVar[str]
    long_running: ClassVar[bool] = False
    summary_fields: ClassVar[tuple[str, ...]] = ()
    replace_on_update_fields: ClassVar[frozenset[str]] = frozenset()

    @abstractmethod
    def schema(self) -> dict[str, Any]:
        """Return the JSON Schema 2020-12 dictionary for this task's `params`."""

    @property
    def runtime_mutable_fields(self) -> list[str]:
        """Sorted list of parameter names mutable via `run_update_params`."""
        props = self.schema().get("properties", {})
        if not isinstance(props, Mapping):
            return []
        return sorted(
            name
            for name, prop in props.items()
            if isinstance(prop, Mapping)
            and prop.get("runtime_mutable") is True
            and not prop.get("x-maacp")
        )

    @property
    def immutable_fields(self) -> list[str]:
        """Sorted list of parameter names immutable once the task has started."""
        props = self.schema().get("properties", {})
        if not isinstance(props, Mapping):
            return []
        return sorted(
            name
            for name, prop in props.items()
            if isinstance(prop, Mapping)
            and (prop.get("runtime_mutable") is False or bool(prop.get("x-maacp")))
        )

    @property
    def maacp_extensions(self) -> list[str]:
        """Sorted list of MAACP-only extension parameters (`x-maacp: true`)."""
        props = self.schema().get("properties", {})
        if not isinstance(props, Mapping):
            return []
        return sorted(
            name
            for name, prop in props.items()
            if isinstance(prop, Mapping) and bool(prop.get("x-maacp"))
        )

    def examples(self) -> list[dict[str, Any]]:
        """Optional parameter examples exposed by `maa_task_schema`."""
        return []

    def notes(self) -> list[str]:
        """Optional usage notes exposed by `maa_task_schema`."""
        return []

    def validate(self, params: dict[str, Any]) -> dict[str, Any]:
        """Validate `params` against `self.schema()` (Draft 2020-12).

        Raises `MaacpError(ErrorCode.SCHEMA_INVALID)` with JSON Pointer details on failure.
        """
        if not isinstance(params, dict):
            raise MaacpError(
                ErrorCode.SCHEMA_INVALID,
                f"Task {self.type} params must be a JSON object",
                details={"errors": [{"pointer": "/", "message": "expected object"}]},
            )
        validator = Draft202012Validator(self.schema())
        errors = sorted(validator.iter_errors(params), key=lambda e: list(e.absolute_path))
        if errors:
            formatted = [
                {
                    "pointer": "/" + "/".join(str(p) for p in err.absolute_path),
                    "message": err.message,
                }
                for err in errors
            ]
            raise MaacpError(
                ErrorCode.SCHEMA_INVALID,
                f"Invalid parameters for task {self.type}",
                details={"task_type": self.type, "errors": formatted},
            )
        return dict(params)

    def warnings(self, params: dict[str, Any]) -> list[WarningDict]:
        """Compute non-blocking warnings for `params` (unknown params, report flags, etc.)."""
        result: list[WarningDict] = []
        props = self.schema().get("properties", {})
        if isinstance(props, Mapping):
            unknown = sorted(k for k in params if k not in props)
            if unknown:
                result.append(make_unknown_param_warning(unknown))
        result.extend(check_report_warnings(params))
        return result

    def prepare(self, params: dict[str, Any], ctx: PrepareContext) -> PreparedTask:
        """Transform validated params into Core-ready params (stripping `x-maacp` keys)."""
        validated = self.validate(params)
        ext_keys = set(self.maacp_extensions)
        core_params = {k: v for k, v in validated.items() if k not in ext_keys}
        return PreparedTask(
            core_type=self.type,
            core_params=core_params,
            effective_params=validated,
            warnings=self.warnings(validated),
        )

    def prepare_update(
        self,
        merged_params: dict[str, Any],
        patch: Mapping[str, Any],
        ctx: PrepareContext,
        *,
        core_params: Mapping[str, Any] | None = None,
    ) -> PreparedTask:
        """Validate and transform merged runtime parameters for `run_update_params`.

        Preserves `prepare()`-generated Core fields in `core_params` (such as materialized
        `filename`, `copilot_list`, or `list`) while synchronizing validated mutable updates.
        """
        validated = self.validate(dict(merged_params))
        ext_keys = set(self.maacp_extensions)
        if core_params is not None:
            next_core: dict[str, Any] = copy.deepcopy(dict(core_params))
            for key in patch:
                if key not in ext_keys and key in validated:
                    next_core[key] = copy.deepcopy(validated[key])
        else:
            next_core = {
                k: copy.deepcopy(v) for k, v in validated.items() if k not in ext_keys
            }
        return PreparedTask(
            core_type=self.type,
            core_params=next_core,
            effective_params=validated,
            warnings=self.warnings(validated),
        )

    @abstractmethod
    def new_parser(self) -> EventParser:
        """Create a fresh per-run `EventParser` instance."""

    @abstractmethod
    def summarize(
        self,
        parser_state: dict[str, Any],
        common: dict[str, Any],
    ) -> dict[str, Any]:
        """Build the task-specific summary payload (`summary.<type>`) from parser state."""


@runtime_checkable
class TaskRegistryProtocol(Protocol):
    """Frozen interface for the 20-task registry (implemented by W4a)."""

    def get(self, task_type: str) -> TaskSpec:
        """Return the `TaskSpec` for `task_type` or raise `SCHEMA_INVALID`."""
        ...

    def has(self, task_type: str) -> bool:
        """Return True if `task_type` is registered."""
        ...

    def list_types(self) -> list[TaskType]:
        """Return all registered task types."""
        ...

    def list_index(self) -> list[dict[str, Any]]:
        """Return `maa_task_schema(type="*")` index entries."""
        ...


__all__ = [
    "ALL_TASK_TYPES",
    "EventParser",
    "PrepareContext",
    "PreparedTask",
    "SemanticEvent",
    "TaskRegistryProtocol",
    "TaskSpec",
    "TaskType",
]
