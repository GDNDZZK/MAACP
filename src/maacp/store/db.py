# SPDX-License-Identifier: AGPL-3.0-only
"""SQLite WAL connection manager and automatic SQL migration runner."""

from __future__ import annotations

import sqlite3
import threading
from collections.abc import Iterator, Sequence
from contextlib import contextmanager, suppress
from pathlib import Path
from typing import Any

from maacp.util.platform import utc_now_iso

_MIGRATIONS_DIR = Path(__file__).resolve().parent / "migrations"


class Database:
    """Thread-safe SQLite database wrapper with WAL mode and auto-migrations."""

    def __init__(self, db_path: Path, *, auto_migrate: bool = True) -> None:
        self._db_path = Path(db_path)
        self._db_path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._conn = sqlite3.connect(
            str(self._db_path),
            check_same_thread=False,
            isolation_level=None,  # explicit transaction management
        )
        self._conn.row_factory = sqlite3.Row
        self._configure_pragmas()
        if auto_migrate:
            self.migrate()

    @property
    def path(self) -> Path:
        return self._db_path

    def _configure_pragmas(self) -> None:
        with self._lock:
            self._conn.execute("PRAGMA journal_mode=WAL;")
            self._conn.execute("PRAGMA synchronous=NORMAL;")
            self._conn.execute("PRAGMA foreign_keys=ON;")
            self._conn.execute("PRAGMA busy_timeout=5000;")

    def migrate(self, migrations_dir: Path | None = None) -> list[int]:
        """Apply all unapplied `NNNN_*.sql` migrations in ascending version order."""
        mdir = migrations_dir or _MIGRATIONS_DIR
        applied_now: list[int] = []
        with self._lock:
            self._conn.execute(
                """
                CREATE TABLE IF NOT EXISTS schema_migrations (
                    version    INTEGER PRIMARY KEY,
                    applied_at TEXT NOT NULL
                )
                """
            )
            rows = self._conn.execute("SELECT version FROM schema_migrations").fetchall()
            applied: set[int] = {int(r["version"]) for r in rows}

            sql_files = sorted(mdir.glob("*.sql"))
            for sql_file in sql_files:
                prefix = sql_file.stem.split("_", 1)[0]
                if not prefix.isdigit():
                    continue
                version = int(prefix)
                if version in applied:
                    continue
                script = sql_file.read_text(encoding="utf-8")
                self._conn.execute("BEGIN")
                try:
                    # Execute statements within the explicit transaction
                    for stmt in _split_sql_statements(script):
                        self._conn.execute(stmt)
                    self._conn.execute(
                        "INSERT INTO schema_migrations (version, applied_at) VALUES (?, ?)",
                        (version, utc_now_iso()),
                    )
                    self._conn.execute("COMMIT")
                except BaseException:
                    self._conn.execute("ROLLBACK")
                    raise
                applied_now.append(version)
        return applied_now

    @contextmanager
    def transaction(self) -> Iterator[sqlite3.Connection]:
        """Run a block inside an atomic IMMEDIATE SQLite transaction."""
        with self._lock:
            if self._conn.in_transaction:
                yield self._conn
                return
            self._conn.execute("BEGIN IMMEDIATE")
            try:
                yield self._conn
            except BaseException:
                self._conn.execute("ROLLBACK")
                raise
            else:
                self._conn.execute("COMMIT")

    def execute(self, sql: str, params: Sequence[Any] = ()) -> sqlite3.Cursor:
        with self._lock:
            return self._conn.execute(sql, params)

    def fetchone(self, sql: str, params: Sequence[Any] = ()) -> sqlite3.Row | None:
        with self._lock:
            return self._conn.execute(sql, params).fetchone()

    def fetchall(self, sql: str, params: Sequence[Any] = ()) -> list[sqlite3.Row]:
        with self._lock:
            return self._conn.execute(sql, params).fetchall()

    def close(self) -> None:
        """Flush WAL checkpoint (best-effort) and close the SQLite connection."""
        with self._lock:
            with suppress(sqlite3.Error):
                self._conn.execute("PRAGMA wal_checkpoint(PASSIVE);")
            self._conn.close()


def _split_sql_statements(script: str) -> list[str]:
    """Split a SQL migration script into individual complete statements."""
    statements: list[str] = []
    buf: list[str] = []
    for line in script.splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("--"):
            continue
        buf.append(line)
        candidate = "\n".join(buf)
        if sqlite3.complete_statement(candidate):
            statements.append(candidate)
            buf.clear()
    leftover = "\n".join(buf).strip()
    if leftover:
        statements.append(leftover)
    return statements


__all__ = ["Database"]
