# SPDX-License-Identifier: AGPL-3.0-only
"""Worker IPC protocol and CoreBackend interface package."""

from __future__ import annotations

from maacp.worker.backend import CoreBackend, EventCallback, FakeScenarioEvent, FakeScenarioLoader
from maacp.worker.protocol import (
    EventFrame,
    RequestFrame,
    ResponseFrame,
    WireFrame,
    WorkerOp,
    decode_frame,
    encode_frame,
    recv_frame,
    send_frame,
)

__all__ = [
    "CoreBackend",
    "EventCallback",
    "EventFrame",
    "FakeScenarioEvent",
    "FakeScenarioLoader",
    "RequestFrame",
    "ResponseFrame",
    "WireFrame",
    "WorkerOp",
    "decode_frame",
    "encode_frame",
    "recv_frame",
    "send_frame",
]
