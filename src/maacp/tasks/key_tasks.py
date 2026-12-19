# SPDX-License-Identifier: AGPL-3.0-only
"""Key task name registry and startup resource existence validation.

Aligned with MCP_SPEC.md §5.2 / §5.3 and IMPLEMENTATION_PLAN.md §3 (W4a) / §6 (V10):
- Maps task types and summary metric groups to MaaCore ProcessTask name prefixes.
- Scans installed MaaResource `tasks/**/*.json` (and `tasks.json`) at startup.
- Emits non-blocking `KEY_TASK_MISSING` warnings when expected prefixes are absent,
  allowing task summaries to return `null` instead of misleading `0` / `false`.
"""

from __future__ import annotations

import json
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from maacp.errors import WarningCode, WarningDict, make_warning
from maacp.gamedata.battle_data import iter_resource_dirs
from maacp.paths import Paths

# Canonical key-task prefix tables per task type.
# Keys are metric group names referenced by each TaskSpec's parser/summarizer;
# values are acceptable ProcessTask name prefixes in MaaResource `tasks/**/*.json`.
STARTUP_KEY_TASKS: dict[str, tuple[str, ...]] = {
    "start_game": ("StartGame",),
    "account_switch": ("AccountManager",),
}

FIGHT_KEY_TASKS: dict[str, tuple[str, ...]] = {
    "start_battle": ("StartButton2",),
    "medicine_confirm": ("MedicineConfirm",),
    "stone_confirm": ("StoneConfirm",),
}

RECRUIT_KEY_TASKS: dict[str, tuple[str, ...]] = {
    "recruit_confirm": ("RecruitConfirm",),
    "recruit_now_confirm": ("RecruitNowConfirm",),
}

INFRAST_KEY_TASKS: dict[str, tuple[str, ...]] = {
    "dorm_double_confirm": ("InfrastDormDoubleConfirmButton",),
}

MALL_KEY_TASKS: dict[str, tuple[str, ...]] = {
    "visit_friends": ("VisitNextFriend", "VisitFriend", "VisitFriends"),
    "shopping": ("Shopping", "MallShopping", "CreditShopping"),
    "purchase_clicks": ("BuyItem", "MallBuyConfirm", "BuyConfirm"),
    "credit_fight": ("CreditFight", "MallCreditFight"),
}

AWARD_KEY_TASKS: dict[str, tuple[str, ...]] = {
    "award": ("AwardBegin", "DailyMission", "WeeklyMission", "MissionAward"),
    "mail": ("ReceiveMail", "MailBegin", "MailReceive"),
    "recruit": ("LimitedGacha", "FreeRecruit", "AwardRecruit"),
    "orundum": ("Orundum", "AwardOrundum", "OrundumSign"),
    "mining": ("Mining", "AwardMining"),
    "specialaccess": ("SpecialAccess", "AwardSpecialAccess"),
    "signinevent": ("SignInEvent", "AwardSignInEvent", "SignIn"),
}

# Baseline W4b tables included so startup validation covers all key-task-dependent tasks
ROGUELIKE_KEY_TASKS: dict[str, tuple[str, ...]] = {
    "start_explore": ("StartExplore",),
    "mission_completed": ("MissionCompletedFlag",),
    "mission_failed": ("MissionFailedFlag",),
    "abandon": ("ExitThenAbandon",),
    "invest_confirm": ("StageTraderInvestConfirm",),
}

RECLAMATION_KEY_TASKS: dict[str, tuple[str, ...]] = {
    "loop": ("ReclamationBegin", "ReclamationLoop", "ReclamationStart"),
    "craft": ("ReclamationCraft", "CraftItem"),
}

OPER_PROGRESS_KEY_TASKS: dict[str, tuple[str, ...]] = {
    "oper_progress": ("OperProgress",),
}

STRONGHOLD_PROTOCOL_KEY_TASKS: dict[str, tuple[str, ...]] = {
    "win": ("StrongholdWin", "StrongholdProtocolWin", "StrongholdVictory"),
    "attempt": ("StrongholdStart", "StrongholdProtocolStart", "StrongholdAttempt"),
}

KEY_TASKS_BY_TYPE: dict[str, dict[str, tuple[str, ...]]] = {
    "StartUp": STARTUP_KEY_TASKS,
    "Fight": FIGHT_KEY_TASKS,
    "Recruit": RECRUIT_KEY_TASKS,
    "Infrast": INFRAST_KEY_TASKS,
    "Mall": MALL_KEY_TASKS,
    "Award": AWARD_KEY_TASKS,
    "Roguelike": ROGUELIKE_KEY_TASKS,
    "Reclamation": RECLAMATION_KEY_TASKS,
    "OperProgress": OPER_PROGRESS_KEY_TASKS,
    "StrongholdProtocol": STRONGHOLD_PROTOCOL_KEY_TASKS,
}


def matches_any_prefix(task_name: str, prefixes: Sequence[str]) -> bool:
    """Return True if `task_name` equals or starts with any prefix in `prefixes`."""
    if not task_name:
        return False
    return any(task_name == prefix or task_name.startswith(prefix) for prefix in prefixes)


def match_key_task_group(
    task_name: str,
    groups: Mapping[str, Sequence[str]],
) -> str | None:
    """Return the first group name in `groups` whose prefix matches `task_name`."""
    for group_name, prefixes in groups.items():
        if matches_any_prefix(task_name, prefixes):
            return group_name
    return None


def all_key_task_prefixes(task_type: str) -> tuple[str, ...]:
    """Return a flattened tuple of all key-task prefixes registered for `task_type`."""
    groups = KEY_TASKS_BY_TYPE.get(task_type, {})
    result: list[str] = []
    for prefixes in groups.values():
        result.extend(prefixes)
    return tuple(result)


def collect_resource_task_names(
    paths: Paths | None = None,
    *,
    resource_dirs: Sequence[Path] | None = None,
) -> tuple[set[str], list[Path]]:
    """Scan `tasks/**/*.json` and `tasks.json` across MaaResource directories.

    Returns `(task_names, scanned_files)`.
    """
    dirs = list(resource_dirs) if resource_dirs is not None else iter_resource_dirs(paths)
    task_names: set[str] = set()
    scanned_files: list[Path] = []
    seen_files: set[Path] = set()

    def _ingest_file(json_path: Path) -> None:
        resolved = json_path.resolve()
        if resolved in seen_files or not resolved.is_file():
            return
        seen_files.add(resolved)
        try:
            payload: Any = json.loads(resolved.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return
        if not isinstance(payload, dict):
            return
        scanned_files.append(resolved)
        for key in payload:
            if isinstance(key, str) and key and not key.startswith("$"):
                task_names.add(key)

    for base_dir in dirs:
        # Check top-level tasks.json (used by activity overlay and legacy resources)
        top_tasks = base_dir / "tasks.json"
        if top_tasks.is_file():
            _ingest_file(top_tasks)

        tasks_dir = base_dir / "tasks"
        if tasks_dir.is_dir():
            for json_file in sorted(tasks_dir.rglob("*.json")):
                _ingest_file(json_file)

    return task_names, scanned_files


@dataclass(frozen=True, slots=True)
class MissingKeyTask:
    """Single missing key-task group detected during resource validation."""

    task_type: str
    group: str
    prefixes: tuple[str, ...]

    def to_warning(self) -> WarningDict:
        joined = ", ".join(self.prefixes)
        return make_warning(
            WarningCode.KEY_TASK_MISSING,
            (
                f"任务 {self.task_type} 的关键任务名分组 '{self.group}' "
                f"（前缀：{joined}）在当前资源 tasks/**/*.json 中未找到，相关统计将返回 null。"
            ),
        )


@dataclass(slots=True)
class KeyTaskValidationResult:
    """Result of validating key-task prefixes against installed MaaResource files."""

    resources_loaded: bool = False
    scanned_files: list[Path] = field(default_factory=list)
    total_resource_tasks: int = 0
    missing: list[MissingKeyTask] = field(default_factory=list)
    missing_by_type: dict[str, set[str]] = field(default_factory=dict)

    @property
    def warnings(self) -> list[WarningDict]:
        return [item.to_warning() for item in self.missing]

    def warnings_for_type(self, task_type: str) -> list[WarningDict]:
        return [item.to_warning() for item in self.missing if item.task_type == task_type]

    def missing_groups_for(self, task_type: str) -> set[str]:
        return set(self.missing_by_type.get(task_type, ()))

    def is_group_available(self, task_type: str, group: str) -> bool:
        """Return False if `group` was confirmed missing in loaded resources."""
        if not self.resources_loaded:
            return True
        return group not in self.missing_by_type.get(task_type, ())


def validate_key_tasks(
    paths: Paths | None = None,
    *,
    resource_dirs: Sequence[Path] | None = None,
    key_tasks: Mapping[str, Mapping[str, Sequence[str]]] | None = None,
) -> KeyTaskValidationResult:
    """Validate key-task prefixes against `resource/tasks/**/*.json`.

    When no resource task JSON files are installed yet, returns
    `KeyTaskValidationResult(resources_loaded=False)` with no spurious warnings.
    """
    task_names, scanned_files = collect_resource_task_names(
        paths=paths,
        resource_dirs=resource_dirs,
    )
    if not scanned_files:
        return KeyTaskValidationResult(
            resources_loaded=False,
            scanned_files=[],
            total_resource_tasks=0,
        )

    table = key_tasks if key_tasks is not None else KEY_TASKS_BY_TYPE
    missing: list[MissingKeyTask] = []
    missing_by_type: dict[str, set[str]] = {}

    for task_type, groups in table.items():
        for group_name, prefixes in groups.items():
            prefix_tuple = tuple(prefixes)
            found = any(matches_any_prefix(name, prefix_tuple) for name in task_names)
            if not found:
                missing.append(
                    MissingKeyTask(
                        task_type=task_type,
                        group=group_name,
                        prefixes=prefix_tuple,
                    )
                )
                missing_by_type.setdefault(task_type, set()).add(group_name)

    return KeyTaskValidationResult(
        resources_loaded=True,
        scanned_files=scanned_files,
        total_resource_tasks=len(task_names),
        missing=missing,
        missing_by_type=missing_by_type,
    )


__all__ = [
    "AWARD_KEY_TASKS",
    "FIGHT_KEY_TASKS",
    "INFRAST_KEY_TASKS",
    "KEY_TASKS_BY_TYPE",
    "MALL_KEY_TASKS",
    "OPER_PROGRESS_KEY_TASKS",
    "RECLAMATION_KEY_TASKS",
    "RECRUIT_KEY_TASKS",
    "ROGUELIKE_KEY_TASKS",
    "STARTUP_KEY_TASKS",
    "STRONGHOLD_PROTOCOL_KEY_TASKS",
    "KeyTaskValidationResult",
    "MissingKeyTask",
    "all_key_task_prefixes",
    "collect_resource_task_names",
    "match_key_task_group",
    "matches_any_prefix",
    "validate_key_tasks",
]
