# SPDX-License-Identifier: AGPL-3.0-only
"""Reference store indexing large payloads (`box_`, `depot_`, `cop_`, `set_`, `infra_`, `run_`).

Strictly aligned with ARCHITECTURE.md §9 and MCP_SPEC.md §8 (`ref_read`).
"""

from __future__ import annotations

import json
import sqlite3
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

from maacp.errors import ErrorCode, MaacpError
from maacp.store.blobs import BlobStore, canonical_json_bytes, sha256_hex
from maacp.store.db import Database
from maacp.util.platform import format_iso_utc, parse_iso_utc, utc_now
from maacp.util.ulid import new_prefixed_id

REF_PREFIX_BY_KIND: dict[str, str] = {
    "box": "box_",
    "depot": "depot_",
    "copilot": "cop_",
    "set": "set_",
    "infra": "infra_",
    "run": "run_",
}

DEFAULT_TTL_SECONDS_BY_KIND: dict[str, int | None] = {
    "box": None,  # Permanent (bounded by keep_per_device)
    "depot": None,  # Permanent (bounded by keep_per_device)
    "copilot": 7 * 86400,
    "set": 3600,
    "infra": 30 * 86400,
    "run": 7 * 86400,
}

_UNSET = object()


@dataclass(frozen=True, slots=True)
class RefRecord:
    """Metadata row stored in the SQLite `refs` table."""

    ref: str
    kind: str
    created_at: str
    expires_at: str | None
    device_uuid: str | None
    meta: dict[str, Any]
    blob_path: str
    sha256: str

    def is_expired(self, *, now: datetime | None = None) -> bool:
        if self.expires_at is None:
            return False
        current = now or utc_now()
        return parse_iso_utc(self.expires_at) <= current

    def to_dict(self) -> dict[str, Any]:
        return {
            "ref": self.ref,
            "kind": self.kind,
            "created_at": self.created_at,
            "expires_at": self.expires_at,
            "device_uuid": self.device_uuid,
            "meta": self.meta,
            "blob_path": self.blob_path,
            "sha256": self.sha256,
        }


def _row_to_record(row: sqlite3.Row) -> RefRecord:
    raw_meta = row["meta_json"]
    try:
        meta = json.loads(raw_meta) if raw_meta else {}
    except json.JSONDecodeError:
        meta = {}
    return RefRecord(
        ref=str(row["ref"]),
        kind=str(row["kind"]),
        created_at=str(row["created_at"]),
        expires_at=str(row["expires_at"]) if row["expires_at"] is not None else None,
        device_uuid=str(row["device_uuid"]) if row["device_uuid"] is not None else None,
        meta=meta if isinstance(meta, dict) else {},
        blob_path=str(row["blob_path"]),
        sha256=str(row["sha256"]),
    )


class RefStore:
    """SQLite-indexed reference store backed by `BlobStore` files."""

    def __init__(
        self,
        db: Database,
        blobs: BlobStore,
        *,
        copilot_ttl_days: int = 7,
        box_keep_per_device: int = 20,
    ) -> None:
        self._db = db
        self._blobs = blobs
        self._copilot_ttl_days = copilot_ttl_days
        self._box_keep_per_device = box_keep_per_device

    @property
    def db(self) -> Database:
        return self._db

    @property
    def blobs(self) -> BlobStore:
        return self._blobs

    def _default_ttl_for_kind(self, kind: str) -> int | None:
        if kind == "copilot":
            return self._copilot_ttl_days * 86400
        return DEFAULT_TTL_SECONDS_BY_KIND.get(kind)

    def put(
        self,
        kind: str,
        data: Any,
        *,
        ref: str | None = None,
        ttl_s: int | object | None = _UNSET,
        device_uuid: str | None = None,
        meta: dict[str, Any] | None = None,
        keep_per_device: int | None = None,
    ) -> RefRecord:
        """Persist `data` as a blob and index it under `ref` (auto-generating ULID if omitted)."""
        prefix = REF_PREFIX_BY_KIND.get(kind, f"{kind}_")
        ref_id = ref or new_prefixed_id(prefix)

        effective_ttl: int | None
        if ttl_s is _UNSET:
            effective_ttl = self._default_ttl_for_kind(kind)
        elif ttl_s is None:
            effective_ttl = None
        else:
            effective_ttl = int(ttl_s)  # type: ignore[arg-type]

        now = utc_now()
        created_at = format_iso_utc(now, timespec="milliseconds")
        expires_at = (
            format_iso_utc(now + timedelta(seconds=effective_ttl), timespec="milliseconds")
            if effective_ttl is not None
            else None
        )

        blob_path, digest = self._blobs.write_json(kind, ref_id, data)
        meta_dict = dict(meta) if meta else {}
        meta_json = json.dumps(meta_dict, ensure_ascii=False, separators=(",", ":"))

        with self._db.transaction() as conn:
            conn.execute(
                """
                INSERT INTO refs
                    (ref, kind, created_at, expires_at, device_uuid, meta_json, blob_path, sha256)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(ref) DO UPDATE SET
                    kind = excluded.kind,
                    created_at = excluded.created_at,
                    expires_at = excluded.expires_at,
                    device_uuid = excluded.device_uuid,
                    meta_json = excluded.meta_json,
                    blob_path = excluded.blob_path,
                    sha256 = excluded.sha256
                """,
                (
                    ref_id,
                    kind,
                    created_at,
                    expires_at,
                    device_uuid,
                    meta_json,
                    str(blob_path),
                    digest,
                ),
            )

        effective_keep = keep_per_device
        if effective_keep is None and kind in {"box", "depot"}:
            effective_keep = self._box_keep_per_device
        if effective_keep is not None and device_uuid:
            self._prune_per_device(kind, device_uuid, keep=effective_keep)

        return RefRecord(
            ref=ref_id,
            kind=kind,
            created_at=created_at,
            expires_at=expires_at,
            device_uuid=device_uuid,
            meta=meta_dict,
            blob_path=str(blob_path),
            sha256=digest,
        )

    def put_prts_copilot(
        self,
        prts_id: int | str,
        data: Any,
        *,
        ttl_s: int | object | None = _UNSET,
        meta: dict[str, Any] | None = None,
    ) -> RefRecord:
        """Store a prts.plus copilot with deterministic ref `cop_prts_<id>_<sha8>`."""
        digest = sha256_hex(canonical_json_bytes(data))
        deterministic_ref = f"cop_prts_{prts_id}_{digest[:8]}"
        return self.put("copilot", data, ref=deterministic_ref, ttl_s=ttl_s, meta=meta)

    def get_record(self, ref: str, *, include_expired: bool = False) -> RefRecord:
        """Fetch metadata record for `ref`, raising `REF_NOT_FOUND` if missing or expired."""
        row = self._db.fetchone("SELECT * FROM refs WHERE ref = ?", (ref,))
        if row is None:
            raise MaacpError(
                ErrorCode.REF_NOT_FOUND,
                f"Reference not found: {ref}",
                details={"ref": ref},
            )
        record = _row_to_record(row)
        if not include_expired and record.is_expired():
            raise MaacpError(
                ErrorCode.REF_NOT_FOUND,
                f"Reference has expired: {ref}",
                details={"ref": ref, "expired_at": record.expires_at},
            )
        return record

    def get(self, ref: str, *, include_expired: bool = False) -> tuple[RefRecord, Any]:
        """Load both metadata `RefRecord` and deserialized JSON payload for `ref`."""
        record = self.get_record(ref, include_expired=include_expired)
        path = Path(record.blob_path)
        if not path.is_file():
            raise MaacpError(
                ErrorCode.REF_NOT_FOUND,
                f"Backing blob missing for reference: {ref}",
                details={"ref": ref, "blob_path": record.blob_path},
            )
        return record, self._blobs.read_json(path)

    def get_latest(
        self,
        kind: str,
        *,
        device_uuid: str | None = None,
    ) -> tuple[RefRecord, Any] | None:
        """Return the most recent non-expired `(RefRecord, data)` for `kind` (and device)."""
        records = self.list(kind=kind, device_uuid=device_uuid, limit=1, offset=0)
        if not records:
            return None
        return self.get(records[0].ref)

    def extend_ttl(self, ref: str, ttl_s: int) -> RefRecord:
        """Extend expiration of an existing ref (e.g. when a copilot is used by a run)."""
        record = self.get_record(ref, include_expired=True)
        new_exp = format_iso_utc(
            utc_now() + timedelta(seconds=ttl_s),
            timespec="milliseconds",
        )
        with self._db.transaction() as conn:
            conn.execute("UPDATE refs SET expires_at = ? WHERE ref = ?", (new_exp, ref))
        return RefRecord(
            ref=record.ref,
            kind=record.kind,
            created_at=record.created_at,
            expires_at=new_exp,
            device_uuid=record.device_uuid,
            meta=record.meta,
            blob_path=record.blob_path,
            sha256=record.sha256,
        )

    def list(
        self,
        kind: str | None = None,
        *,
        device_uuid: str | None = None,
        limit: int = 50,
        offset: int = 0,
        include_expired: bool = False,
    ) -> list[RefRecord]:
        """List stored references ordered newest-first."""
        clauses: list[str] = []
        params: list[Any] = []
        if kind is not None:
            clauses.append("kind = ?")
            params.append(kind)
        if device_uuid is not None:
            clauses.append("device_uuid = ?")
            params.append(device_uuid)
        if not include_expired:
            now_iso = format_iso_utc(utc_now(), timespec="milliseconds")
            clauses.append("(expires_at IS NULL OR expires_at > ?)")
            params.append(now_iso)

        where_sql = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        sql = (
            f"SELECT * FROM refs {where_sql} "
            f"ORDER BY created_at DESC, ref DESC LIMIT ? OFFSET ?"
        )
        params.extend([limit, offset])
        rows = self._db.fetchall(sql, params)
        return [_row_to_record(r) for r in rows]

    def delete(self, ref: str) -> bool:
        """Delete a reference record and its underlying blob file."""
        row = self._db.fetchone("SELECT blob_path FROM refs WHERE ref = ?", (ref,))
        if row is None:
            return False
        blob_path = str(row["blob_path"])
        with self._db.transaction() as conn:
            conn.execute("DELETE FROM refs WHERE ref = ?", (ref,))
        self._blobs.delete(blob_path)
        return True

    def expire(self, *, now: datetime | None = None) -> int:
        """Delete all expired references and their blobs; return number removed."""
        cutoff = format_iso_utc(now or utc_now(), timespec="milliseconds")
        rows = self._db.fetchall(
            "SELECT ref, blob_path FROM refs WHERE expires_at IS NOT NULL AND expires_at <= ?",
            (cutoff,),
        )
        if not rows:
            return 0
        refs_to_delete = [str(r["ref"]) for r in rows]
        blob_paths = [str(r["blob_path"]) for r in rows]
        with self._db.transaction() as conn:
            conn.executemany("DELETE FROM refs WHERE ref = ?", [(r,) for r in refs_to_delete])
        for path in blob_paths:
            self._blobs.delete(path)
        return len(refs_to_delete)

    def read_slice(
        self,
        ref: str,
        *,
        offset: int = 0,
        limit: int = 50,
        field: str | None = None,
    ) -> dict[str, Any]:
        """Read a paginated slice of a stored reference (for `ref_read` / MCP Resources).

        - If target value is a JSON list: returns `items[offset : offset + limit]`.
        - If target value is a JSON dict: returns sliced `[{key, value}]` entries or
          `field`-selected sub-value if `field` is given.
        - If target value is a string: slices by lines and returns `text`.
        """
        if offset < 0 or limit <= 0:
            raise MaacpError(
                ErrorCode.SCHEMA_INVALID,
                "offset must be >= 0 and limit must be > 0",
                details={"offset": offset, "limit": limit},
            )
        record, payload = self.get(ref)
        target: Any = payload
        if field is not None:
            if not isinstance(payload, dict) or field not in payload:
                raise MaacpError(
                    ErrorCode.REF_NOT_FOUND,
                    f"Field {field!r} not found in reference {ref}",
                    details={"ref": ref, "field": field},
                )
            target = payload[field]

        if isinstance(target, list):
            total = len(target)
            sliced = target[offset : offset + limit]
            next_offset = offset + len(sliced) if offset + len(sliced) < total else None
            return {
                "ref": record.ref,
                "kind": record.kind,
                "mime": "application/json",
                "total": total,
                "offset": offset,
                "items": sliced,
                "next_offset": next_offset,
            }

        if isinstance(target, dict):
            entries = [{"key": k, "value": v} for k, v in target.items()]
            total = len(entries)
            sliced = entries[offset : offset + limit]
            next_offset = offset + len(sliced) if offset + len(sliced) < total else None
            return {
                "ref": record.ref,
                "kind": record.kind,
                "mime": "application/json",
                "total": total,
                "offset": offset,
                "items": sliced,
                "next_offset": next_offset,
            }

        text = target if isinstance(target, str) else json.dumps(target, ensure_ascii=False)
        lines = text.splitlines()
        total = len(lines)
        sliced_lines = lines[offset : offset + limit]
        next_offset = offset + len(sliced_lines) if offset + len(sliced_lines) < total else None
        return {
            "ref": record.ref,
            "kind": record.kind,
            "mime": "text/plain",
            "total": total,
            "offset": offset,
            "text": "\n".join(sliced_lines),
            "next_offset": next_offset,
        }

    def _prune_per_device(self, kind: str, device_uuid: str, *, keep: int) -> int:
        """Keep at most `keep` most recent entries for `(kind, device_uuid)`."""
        rows = self._db.fetchall(
            """
            SELECT ref, blob_path FROM refs
            WHERE kind = ? AND device_uuid = ?
            ORDER BY created_at DESC, ref DESC
            LIMIT -1 OFFSET ?
            """,
            (kind, device_uuid, keep),
        )
        if not rows:
            return 0
        with self._db.transaction() as conn:
            conn.executemany(
                "DELETE FROM refs WHERE ref = ?",
                [(str(r["ref"]),) for r in rows],
            )
        for row in rows:
            self._blobs.delete(str(row["blob_path"]))
        return len(rows)


__all__ = [
    "DEFAULT_TTL_SECONDS_BY_KIND",
    "REF_PREFIX_BY_KIND",
    "RefRecord",
    "RefStore",
]
