# SPDX-License-Identifier: AGPL-3.0-only
"""TaskRegistry mapping MaaCore task types to `TaskSpec` implementations.

Registers all 10 Group A TaskSpecs directly and dynamically discovers W4b's
10 Group B TaskSpecs so W4a works standalone and automatically forms the full
20-task registry once W4b modules are present.
"""

from __future__ import annotations

import importlib
from collections.abc import Iterable
from typing import Any

from maacp.errors import ErrorCode, MaacpError
from maacp.tasks.award import AwardTaskSpec
from maacp.tasks.base import ALL_TASK_TYPES, TaskSpec, TaskType
from maacp.tasks.closedown import CloseDownTaskSpec
from maacp.tasks.depot import DepotTaskSpec
from maacp.tasks.fight import FightTaskSpec
from maacp.tasks.infrast import InfrastTaskSpec
from maacp.tasks.mall import MallTaskSpec
from maacp.tasks.operbox import OperBoxTaskSpec
from maacp.tasks.recruit import RecruitTaskSpec
from maacp.tasks.startup import StartUpTaskSpec
from maacp.tasks.switch_theme import SwitchThemeTaskSpec

GROUP_A_SPECS: tuple[type[TaskSpec], ...] = (
    StartUpTaskSpec,
    CloseDownTaskSpec,
    FightTaskSpec,
    RecruitTaskSpec,
    InfrastTaskSpec,
    MallTaskSpec,
    AwardTaskSpec,
    DepotTaskSpec,
    OperBoxTaskSpec,
    SwitchThemeTaskSpec,
)

# Canonical W4b (Group B) module/class targets loaded dynamically
GROUP_B_SPEC_TARGETS: tuple[tuple[str, str], ...] = (
    ("maacp.tasks.roguelike", "RoguelikeTaskSpec"),
    ("maacp.tasks.reclamation", "ReclamationTaskSpec"),
    ("maacp.tasks.copilot", "CopilotTaskSpec"),
    ("maacp.tasks.sss_copilot", "SSSCopilotTaskSpec"),
    ("maacp.tasks.paradox_copilot", "ParadoxCopilotTaskSpec"),
    ("maacp.tasks.custom", "CustomTaskSpec"),
    ("maacp.tasks.single_step", "SingleStepTaskSpec"),
    ("maacp.tasks.video_recognition", "VideoRecognitionTaskSpec"),
    ("maacp.tasks.oper_progress", "OperProgressTaskSpec"),
    ("maacp.tasks.stronghold_protocol", "StrongholdProtocolTaskSpec"),
)

_CANONICAL_ORDER: dict[str, int] = {t: idx for idx, t in enumerate(ALL_TASK_TYPES)}


class TaskRegistry:
    """In-memory registry of MaaCore `TaskSpec` instances (`TaskRegistryProtocol`)."""

    def __init__(self, specs: Iterable[TaskSpec] = ()) -> None:
        self._specs: dict[str, TaskSpec] = {}
        for spec in specs:
            self.register(spec)

    def register(self, spec: TaskSpec) -> None:
        """Register or replace a `TaskSpec` by its canonical `spec.type`."""
        self._specs[spec.type] = spec

    def get(self, task_type: str) -> TaskSpec:
        """Return the `TaskSpec` for `task_type` or raise `SCHEMA_INVALID`."""
        spec = self._specs.get(task_type)
        if spec is None:
            raise MaacpError(
                ErrorCode.SCHEMA_INVALID,
                f"Unknown or unregistered task type: {task_type!r}",
                details={
                    "task_type": task_type,
                    "available_types": list(self.list_types()),
                },
                hint="调用 maa_task_schema(type='*') 查看全部可用任务类型",
            )
        return spec

    def has(self, task_type: str) -> bool:
        """Return True if `task_type` is registered."""
        return task_type in self._specs

    def list_types(self) -> list[TaskType]:
        """Return all registered task types in canonical `ALL_TASK_TYPES` order."""
        ordered = sorted(
            self._specs.keys(),
            key=lambda name: (_CANONICAL_ORDER.get(name, 10_000), name),
        )
        return ordered  # type: ignore[return-value]

    def list_index(self) -> list[dict[str, Any]]:
        """Return `maa_task_schema(type='*')` summary index entries."""
        entries: list[dict[str, Any]] = []
        for task_type in self.list_types():
            spec = self._specs[task_type]
            entries.append(
                {
                    "type": spec.type,
                    "title": spec.title,
                    "summary_fields": list(spec.summary_fields),
                    "long_running": spec.long_running,
                }
            )
        return entries

    def schema_response(
        self,
        task_type: str,
        *,
        core_version: str | None = None,
    ) -> dict[str, Any]:
        """Build the `maa_task_schema` response payload (MCP_SPEC.md §3.1)."""
        if task_type == "*":
            return {
                "ok": True,
                "tasks": self.list_index(),
            }
        spec = self.get(task_type)
        return {
            "ok": True,
            "type": spec.type,
            "core_version": core_version,
            "schema": spec.schema(),
            "runtime_mutable_fields": spec.runtime_mutable_fields,
            "immutable_fields": spec.immutable_fields,
            "maacp_extensions": spec.maacp_extensions,
            "examples": spec.examples(),
            "notes": spec.notes(),
        }

    def __len__(self) -> int:
        return len(self._specs)

    def __contains__(self, task_type: object) -> bool:
        return isinstance(task_type, str) and task_type in self._specs


def build_default_registry(*, strict: bool = False) -> TaskRegistry:
    """Build a `TaskRegistry` populated with Group A and dynamically discovered Group B specs.

    - Always registers all 10 `GROUP_A_SPECS`.
    - Dynamically imports each `(module, class_name)` in `GROUP_B_SPEC_TARGETS`.
    - When `strict=False` (default): missing Group B modules are silently skipped so
      W4a can run independently before W4b lands.
    - When `strict=True`: raises `ImportError` if any Group B module or class is missing.
    """
    registry = TaskRegistry(spec_cls() for spec_cls in GROUP_A_SPECS)

    for module_name, class_name in GROUP_B_SPEC_TARGETS:
        try:
            module = importlib.import_module(module_name)
        except ModuleNotFoundError as exc:
            if strict:
                raise ImportError(
                    f"Required Group B task module {module_name!r} is missing"
                ) from exc
            continue
        spec_cls = getattr(module, class_name, None)
        if spec_cls is None:
            if strict:
                raise ImportError(
                    f"Required TaskSpec class {class_name!r} not found in {module_name!r}"
                )
            continue
        registry.register(spec_cls())

    return registry


__all__ = [
    "GROUP_A_SPECS",
    "GROUP_B_SPEC_TARGETS",
    "TaskRegistry",
    "build_default_registry",
]
