# SPDX-License-Identifier: AGPL-3.0-only
"""Copilot pure-whitelist validation, SSS validation, and v2 -> v3 module migration."""

from __future__ import annotations

from maacp.copilot.migrate import MODULE_LETTER_TO_V3, migrate_v2_to_v3, needs_module_table
from maacp.copilot.module_table import (
    DEFAULT_UNIEQUIP_URL,
    MODULE_TABLE_TTL_SECONDS,
    ModuleTable,
    ModuleTableStore,
    build_module_table_from_uniequip,
)
from maacp.copilot.sss import SSS_STAGE_KEYS, SSS_TOP_LEVEL_KEYS, validate_sss_copilot
from maacp.copilot.validate import (
    VALID_COPILOT_KINDS,
    CopilotValidationResult,
    CopilotValidator,
    validate_copilot,
)
from maacp.copilot.whitelist import (
    ACTION_KEYS,
    ACTION_TYPE_ALIASES,
    CANONICAL_ACTION_TYPES,
    DIRECTION_VALUES,
    MAX_ACTIONS,
    MAX_JSON_BYTES,
    MAX_NESTING_DEPTH,
    MAX_STRING_LENGTH,
    OPER_KEYS,
    REQUIREMENT_KEYS,
    TOP_LEVEL_KEYS,
    resolve_action_type,
    validate_single_action,
)

__all__ = [
    "ACTION_KEYS",
    "ACTION_TYPE_ALIASES",
    "CANONICAL_ACTION_TYPES",
    "DEFAULT_UNIEQUIP_URL",
    "DIRECTION_VALUES",
    "MAX_ACTIONS",
    "MAX_JSON_BYTES",
    "MAX_NESTING_DEPTH",
    "MAX_STRING_LENGTH",
    "MODULE_LETTER_TO_V3",
    "MODULE_TABLE_TTL_SECONDS",
    "OPER_KEYS",
    "REQUIREMENT_KEYS",
    "SSS_STAGE_KEYS",
    "SSS_TOP_LEVEL_KEYS",
    "TOP_LEVEL_KEYS",
    "VALID_COPILOT_KINDS",
    "CopilotValidationResult",
    "CopilotValidator",
    "ModuleTable",
    "ModuleTableStore",
    "build_module_table_from_uniequip",
    "migrate_v2_to_v3",
    "needs_module_table",
    "resolve_action_type",
    "validate_copilot",
    "validate_single_action",
    "validate_sss_copilot",
]
