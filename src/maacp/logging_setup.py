# SPDX-License-Identifier: AGPL-3.0-only
"""Structured JSON logging, rotating file handlers, and secret redaction.

Implements ARCHITECTURE.md §6.3.
"""

from __future__ import annotations

import contextvars
import json
import logging
import re
import sys
from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from datetime import UTC, datetime
from logging.handlers import RotatingFileHandler
from pathlib import Path
from typing import Any

REDACTED = "***"

_SENSITIVE_KEYS: frozenset[str] = frozenset(
    {
        "token",
        "authorization",
        "cdk",
        "mirrorchyan_cdk",
        "authkey",
        "maacp_ipc_authkey",
        "maacp_mirrorchyan__cdk",
        "github_token",
    }
)

# Regex patterns to scrub secrets embedded inside free-form log strings or URLs
_SECRET_PATTERNS: tuple[tuple[re.Pattern[str], str], ...] = (
    # Authorization: Bearer <secret>
    (
        re.compile(r"(?i)(authorization\s*[:=]\s*bearer\s+)([^\s,;\"']+)"),
        rf"\1{REDACTED}",
    ),
    # Standalone Bearer <secret>
    (
        re.compile(r"(?i)(\bbearer\s+)([A-Za-z0-9._~+/=-]{8,})"),
        rf"\1{REDACTED}",
    ),
    # Query parameters: ?cdk=... or &token=...
    (
        re.compile(r"(?i)([?&](?:cdk|mirrorchyan_cdk|token)=)([^&\s\"']+)"),
        rf"\1{REDACTED}",
    ),
    # Key-value pairs in text / JSON: "token": "..." or cdk=...
    (
        re.compile(
            r'(?i)(["\']?(?:mirrorchyan_cdk|cdk|token|authorization|authkey)["\']?\s*[:=]\s*["\']?)([^"\'\s,}\]]+)'
        ),
        rf"\1{REDACTED}",
    ),
)

_ctx_instance_id: contextvars.ContextVar[str | None] = contextvars.ContextVar(
    "maacp_log_instance_id", default=None
)
_ctx_run_id: contextvars.ContextVar[str | None] = contextvars.ContextVar(
    "maacp_log_run_id", default=None
)


@contextmanager
def log_context(
    *, instance_id: str | None = None, run_id: str | None = None
) -> Iterator[None]:
    """Temporarily attach `instance_id` and/or `run_id` to log records."""
    tok_inst = _ctx_instance_id.set(instance_id) if instance_id is not None else None
    tok_run = _ctx_run_id.set(run_id) if run_id is not None else None
    try:
        yield
    finally:
        if tok_inst is not None:
            _ctx_instance_id.reset(tok_inst)
        if tok_run is not None:
            _ctx_run_id.reset(tok_run)


def redact_text(text: str) -> str:
    """Scrub sensitive tokens/CDKs/Authorization headers from a string."""
    result = text
    for pattern, replacement in _SECRET_PATTERNS:
        result = pattern.sub(replacement, result)
    return result


def redact_value(value: Any) -> Any:
    """Recursively redact sensitive keys and secret patterns in nested structures."""
    if isinstance(value, str):
        return redact_text(value)
    if isinstance(value, Mapping):
        sanitized: dict[str, Any] = {}
        for k, v in value.items():
            key_str = str(k)
            if key_str.lower() in _SENSITIVE_KEYS:
                sanitized[key_str] = REDACTED
            else:
                sanitized[key_str] = redact_value(v)
        return sanitized
    if isinstance(value, list):
        return [redact_value(item) for item in value]
    if isinstance(value, tuple):
        return tuple(redact_value(item) for item in value)
    return value


class RedactingFilter(logging.Filter):
    """Logging filter that scrubs secrets from message, args, and extra attributes."""

    def filter(self, record: logging.LogRecord) -> bool:
        if isinstance(record.msg, str):
            record.msg = redact_text(record.msg)
        if record.args:
            if isinstance(record.args, Mapping):
                record.args = redact_value(record.args)
            elif isinstance(record.args, tuple):
                record.args = tuple(redact_value(a) for a in record.args)
            else:
                record.args = redact_value(record.args)
        for attr in ("extra_data", "details", "headers", "params"):
            if hasattr(record, attr):
                setattr(record, attr, redact_value(getattr(record, attr)))
        return True


class JsonLineFormatter(logging.Formatter):
    """Formats log records as single-line UTF-8 JSON per ARCHITECTURE.md §6.3."""

    def format(self, record: logging.LogRecord) -> str:
        ts = datetime.fromtimestamp(record.created, tz=UTC).isoformat(timespec="milliseconds")
        if ts.endswith("+00:00"):
            ts = ts[:-6] + "Z"

        payload: dict[str, Any] = {
            "ts": ts,
            "level": record.levelname,
            "logger": record.name,
            "msg": redact_text(record.getMessage()),
        }

        instance_id = getattr(record, "instance_id", None) or _ctx_instance_id.get()
        if instance_id:
            payload["instance_id"] = instance_id

        run_id = getattr(record, "run_id", None) or _ctx_run_id.get()
        if run_id:
            payload["run_id"] = run_id

        extra_data = getattr(record, "extra_data", None)
        if isinstance(extra_data, Mapping):
            for k, v in redact_value(extra_data).items():
                if k not in payload:
                    payload[k] = v

        if record.exc_info and record.exc_info[0] is not None:
            payload["exc"] = redact_text(self.formatException(record.exc_info))

        return json.dumps(payload, ensure_ascii=False, separators=(",", ":"))


def setup_logging(
    log_file: Path | None = None,
    *,
    level: str = "INFO",
    logger_name: str = "maacp",
    max_bytes: int = 10 * 1024 * 1024,
    backup_count: int = 5,
    also_stderr: bool = False,
) -> logging.Logger:
    """Configure structured rotating JSON logging for daemon or worker processes."""
    logger = logging.getLogger(logger_name)
    numeric_level = getattr(logging, level.upper(), logging.INFO)
    logger.setLevel(numeric_level)
    logger.propagate = False

    # Close and clear existing handlers to avoid duplicate outputs on reload
    for handler in list(logger.handlers):
        logger.removeHandler(handler)
        handler.close()

    formatter = JsonLineFormatter()
    redactor = RedactingFilter()

    if log_file is not None:
        log_file.parent.mkdir(parents=True, exist_ok=True)
        file_handler = RotatingFileHandler(
            filename=str(log_file),
            maxBytes=max_bytes,
            backupCount=backup_count,
            encoding="utf-8",
        )
        file_handler.setFormatter(formatter)
        file_handler.addFilter(redactor)
        logger.addHandler(file_handler)

    if also_stderr or log_file is None:
        stream_handler = logging.StreamHandler(sys.stderr)
        stream_handler.setFormatter(formatter)
        stream_handler.addFilter(redactor)
        logger.addHandler(stream_handler)

    return logger


__all__ = [
    "REDACTED",
    "JsonLineFormatter",
    "RedactingFilter",
    "log_context",
    "redact_text",
    "redact_value",
    "setup_logging",
]
