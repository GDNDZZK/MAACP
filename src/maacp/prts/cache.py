# SPDX-License-Identifier: AGPL-3.0-only
"""SQLite + filesystem HTTP cache for prts.plus with TTL and ETag/304 renewal.

Uses the ``prts_cache(url PK, etag, fetched_at, ttl, body_path)`` table created
by ``0001_init.sql`` and stores canonical JSON payloads under
``<MAACP_HOME>/cache/prts/<sha256(key)>.json``.
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.parse import urlencode

from maacp.store.blobs import canonical_json_bytes
from maacp.store.db import Database
from maacp.util.atomic import atomic_write_bytes


@dataclass(frozen=True, slots=True)
class CacheEntry:
    """Deserialized cache entry returned by :class:`PrtsCache`."""

    url: str
    etag: str | None
    fetched_at: float
    ttl: int
    body_path: Path
    is_fresh: bool
    data: Any


def make_cache_key(
    method: str,
    full_url: str,
    *,
    params: Mapping[str, Any] | None = None,
    json_body: Mapping[str, Any] | None = None,
) -> str:
    """Build a deterministic cache key for GET or POST requests."""
    verb = method.upper()
    url_part = full_url
    if params:
        sorted_items = sorted(
            ((str(k), str(v)) for k, v in params.items() if v is not None),
            key=lambda kv: kv[0],
        )
        if sorted_items:
            sep = "&" if "?" in url_part else "?"
            url_part = f"{url_part}{sep}{urlencode(sorted_items)}"

    if verb == "GET" and json_body is None:
        return url_part

    if json_body is not None:
        body_hash = hashlib.sha256(canonical_json_bytes(dict(json_body))).hexdigest()
        return f"{verb} {url_part}#{body_hash}"
    return f"{verb} {url_part}"


class PrtsCache:
    """TTL + ETag conditional-request cache backed by ``Database`` and disk files."""

    def __init__(
        self,
        db: Database,
        cache_dir: Path,
        *,
        clock: Callable[[], float] | None = None,
    ) -> None:
        self._db = db
        self._cache_dir = Path(cache_dir)
        self._cache_dir.mkdir(parents=True, exist_ok=True)
        self._clock: Callable[[], float] = clock or time.time

    @property
    def cache_dir(self) -> Path:
        return self._cache_dir

    def _body_path_for(self, key: str) -> Path:
        digest = hashlib.sha256(key.encode("utf-8")).hexdigest()
        return self._cache_dir / f"{digest}.json"

    def get(self, key: str) -> CacheEntry | None:
        """Retrieve a cache entry (fresh OR stale-with-ETag for conditional GET).

        Returns ``None`` if absent or if the backing body file is missing/corrupt.
        """
        row = self._db.fetchone(
            "SELECT url, etag, fetched_at, ttl, body_path FROM prts_cache WHERE url = ?",
            (key,),
        )
        if row is None:
            return None

        body_path = Path(str(row["body_path"]))
        if not body_path.is_file():
            self.delete(key)
            return None

        try:
            payload = json.loads(body_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            self.delete(key)
            return None

        fetched_at = float(row["fetched_at"])
        ttl = int(row["ttl"])
        now = self._clock()
        is_fresh = ttl > 0 and (now - fetched_at) < ttl
        etag = str(row["etag"]) if row["etag"] is not None else None

        return CacheEntry(
            url=str(row["url"]),
            etag=etag,
            fetched_at=fetched_at,
            ttl=ttl,
            body_path=body_path,
            is_fresh=is_fresh,
            data=payload,
        )

    def put(
        self,
        key: str,
        data: Any,
        *,
        ttl: int,
        etag: str | None = None,
    ) -> CacheEntry:
        """Atomically persist ``data`` and upsert its metadata in ``prts_cache``."""
        now = self._clock()
        body_path = self._body_path_for(key)
        raw = json.dumps(data, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        atomic_write_bytes(body_path, raw)

        with self._db.transaction() as conn:
            conn.execute(
                """
                INSERT INTO prts_cache (url, etag, fetched_at, ttl, body_path)
                VALUES (?, ?, ?, ?, ?)
                ON CONFLICT(url) DO UPDATE SET
                    etag = excluded.etag,
                    fetched_at = excluded.fetched_at,
                    ttl = excluded.ttl,
                    body_path = excluded.body_path
                """,
                (key, etag, now, int(ttl), str(body_path)),
            )

        return CacheEntry(
            url=key,
            etag=etag,
            fetched_at=now,
            ttl=int(ttl),
            body_path=body_path,
            is_fresh=int(ttl) > 0,
            data=data,
        )

    def touch(
        self,
        key: str,
        *,
        ttl: int,
        etag: str | None = None,
    ) -> CacheEntry | None:
        """Renew TTL on HTTP ``304 Not Modified`` without rewriting the body."""
        existing = self.get(key)
        if existing is None:
            return None
        now = self._clock()
        new_etag = etag if etag is not None else existing.etag
        with self._db.transaction() as conn:
            conn.execute(
                """
                UPDATE prts_cache
                SET fetched_at = ?, ttl = ?, etag = ?
                WHERE url = ?
                """,
                (now, int(ttl), new_etag, key),
            )
        return CacheEntry(
            url=existing.url,
            etag=new_etag,
            fetched_at=now,
            ttl=int(ttl),
            body_path=existing.body_path,
            is_fresh=int(ttl) > 0,
            data=existing.data,
        )

    def delete(self, key: str) -> bool:
        """Delete a cache entry and its backing body file."""
        row = self._db.fetchone("SELECT body_path FROM prts_cache WHERE url = ?", (key,))
        if row is None:
            return False
        body_path = Path(str(row["body_path"]))
        with self._db.transaction() as conn:
            conn.execute("DELETE FROM prts_cache WHERE url = ?", (key,))
        with contextlib.suppress(OSError):
            body_path.unlink(missing_ok=True)
        return True

    def purge_expired(self, *, grace_s: float = 0.0) -> int:
        """Remove entries expired for at least ``grace_s`` seconds."""
        now = self._clock()
        rows = self._db.fetchall(
            "SELECT url, body_path FROM prts_cache WHERE (? - fetched_at) >= (ttl + ?)",
            (now, float(grace_s)),
        )
        if not rows:
            return 0
        with self._db.transaction() as conn:
            conn.executemany(
                "DELETE FROM prts_cache WHERE url = ?",
                [(str(r["url"]),) for r in rows],
            )
        for row in rows:
            with contextlib.suppress(OSError):
                Path(str(row["body_path"])).unlink(missing_ok=True)
        return len(rows)


__all__ = [
    "CacheEntry",
    "PrtsCache",
    "make_cache_key",
]
