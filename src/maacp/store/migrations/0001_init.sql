-- SPDX-License-Identifier: AGPL-3.0-only
-- MAACP initial SQLite schema (ARCHITECTURE.md §9)

CREATE TABLE IF NOT EXISTS schema_migrations (
    version     INTEGER PRIMARY KEY,
    applied_at  TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS refs (
    ref         TEXT PRIMARY KEY,
    kind        TEXT NOT NULL,
    created_at  TEXT NOT NULL,
    expires_at  TEXT,
    device_uuid TEXT,
    meta_json   TEXT NOT NULL DEFAULT '{}',
    blob_path   TEXT NOT NULL,
    sha256      TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_refs_kind_created
    ON refs (kind, created_at DESC);

CREATE INDEX IF NOT EXISTS idx_refs_kind_device_created
    ON refs (kind, device_uuid, created_at DESC);

CREATE INDEX IF NOT EXISTS idx_refs_expires_at
    ON refs (expires_at)
    WHERE expires_at IS NOT NULL;

CREATE TABLE IF NOT EXISTS runs (
    run_id       TEXT PRIMARY KEY,
    instance_id  TEXT NOT NULL,
    type         TEXT NOT NULL,
    state        TEXT NOT NULL,
    started_at   TEXT NOT NULL,
    ended_at     TEXT,
    summary_path TEXT
);

CREATE INDEX IF NOT EXISTS idx_runs_instance_started
    ON runs (instance_id, started_at DESC);

CREATE INDEX IF NOT EXISTS idx_runs_started
    ON runs (started_at DESC);

CREATE TABLE IF NOT EXISTS prts_cache (
    url        TEXT PRIMARY KEY,
    etag       TEXT,
    fetched_at REAL NOT NULL,
    ttl        INTEGER NOT NULL,
    body_path  TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_prts_cache_fetched_at
    ON prts_cache (fetched_at);
