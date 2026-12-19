# SPDX-License-Identifier: AGPL-3.0-only
"""Box snapshot storage and recruit potential overlay (`BoxService`)."""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

from maacp.box.overlay import (
    MAX_POTENTIAL,
    build_box_lookup,
    compute_box_status,
    format_potential_badge,
    overlay_operators_with_box,
    overlay_recruit,
)
from maacp.box.store import (
    BoxStore,
    extract_merged_box_operators,
    normalize_operator_record,
)
from maacp.store.refs import RefRecord, RefStore


class BoxService:
    """Service container implementation conforming to `BoxServiceProtocol`."""

    def __init__(
        self,
        refs: RefStore,
        *,
        instance_uuid_resolver: Callable[[str], str | None] | None = None,
    ) -> None:
        self._store = BoxStore(refs, instance_uuid_resolver=instance_uuid_resolver)

    @property
    def store(self) -> BoxStore:
        return self._store

    def save(
        self,
        *,
        all_opers: list[dict[str, Any]] | None = None,
        own_opers: list[dict[str, Any]] | None = None,
        device_uuid: str | None = None,
        instance_id: str | None = None,
        ts: str | None = None,
        meta: dict[str, Any] | None = None,
    ) -> RefRecord:
        return self._store.save(
            all_opers=all_opers,
            own_opers=own_opers,
            device_uuid=device_uuid,
            instance_id=instance_id,
            ts=ts,
            meta=meta,
        )

    def resolve_ref(self, box_ref: str, *, device_uuid: str | None = None) -> str:
        return self._store.resolve_ref(box_ref, device_uuid=device_uuid)

    def query(self, **kwargs: Any) -> dict[str, Any]:
        return self._store.query(**kwargs)

    def overlay_recruit(
        self,
        opers: list[dict[str, Any]],
        *,
        box_ref: str | None = None,
        device_uuid: str | None = None,
    ) -> list[dict[str, Any]]:
        return overlay_recruit(
            self._store,
            opers,
            box_ref=box_ref,
            device_uuid=device_uuid,
        )


__all__ = [
    "MAX_POTENTIAL",
    "BoxService",
    "BoxStore",
    "build_box_lookup",
    "compute_box_status",
    "extract_merged_box_operators",
    "format_potential_badge",
    "normalize_operator_record",
    "overlay_operators_with_box",
    "overlay_recruit",
]
