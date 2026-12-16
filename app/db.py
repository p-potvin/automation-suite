"""Async SQLite (WAL-mode) database connection manager, schema, migrations, and retention."""

from __future__ import annotations

import asyncio
import time
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any, AsyncIterator, Iterable, Optional, Union

import aiosqlite

SCHEMA_VERSION = 1

SCHEMA_STATEMENTS: tuple[str, ...] = (
    """
    CREATE TABLE IF NOT EXISTS schema_migrations (
        version INTEGER PRIMARY KEY,
        applied_at INTEGER NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS app_configs (
        key TEXT PRIMARY KEY,
        value_json TEXT NOT NULL,
        updated_at INTEGER NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS profiles (
        id TEXT PRIMARY KEY,
        name TEXT NOT NULL UNIQUE,
        engine TEXT NOT NULL,
        dir_path TEXT NOT NULL,
        user_agent TEXT,
        locale TEXT NOT NULL DEFAULT 'en-US',
        timezone TEXT,
        notes TEXT,
        created_at INTEGER NOT NULL,
        updated_at INTEGER NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS cookie_pools (
        id TEXT PRIMARY KEY,
        name TEXT NOT NULL UNIQUE,
        description TEXT,
        created_at INTEGER NOT NULL,
        updated_at INTEGER NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS profile_shared_pools (
        profile_id TEXT NOT NULL,
        pool_id TEXT NOT NULL,
        attached_at INTEGER NOT NULL,
        PRIMARY KEY (profile_id, pool_id),
        FOREIGN KEY (profile_id) REFERENCES profiles(id) ON DELETE CASCADE,
        FOREIGN KEY (pool_id) REFERENCES cookie_pools(id) ON DELETE CASCADE
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS cookies (
        id TEXT PRIMARY KEY,
        profile_id TEXT,
        pool_id TEXT,
        name TEXT NOT NULL,
        value TEXT NOT NULL,
        domain TEXT NOT NULL,
        path TEXT NOT NULL DEFAULT '/',
        expires REAL,
        http_only INTEGER NOT NULL DEFAULT 0,
        secure INTEGER NOT NULL DEFAULT 0,
        same_site TEXT,
        updated_at INTEGER NOT NULL,
        CHECK (
            (profile_id IS NOT NULL AND pool_id IS NULL)
            OR (profile_id IS NULL AND pool_id IS NOT NULL)
        ),
        FOREIGN KEY (profile_id) REFERENCES profiles(id) ON DELETE CASCADE,
        FOREIGN KEY (pool_id) REFERENCES cookie_pools(id) ON DELETE CASCADE
    )
    """,
    """
    CREATE UNIQUE INDEX IF NOT EXISTS idx_cookies_profile_unique
    ON cookies(profile_id, name, domain, path)
    WHERE profile_id IS NOT NULL
    """,
    """
    CREATE UNIQUE INDEX IF NOT EXISTS idx_cookies_pool_unique
    ON cookies(pool_id, name, domain, path)
    WHERE pool_id IS NOT NULL
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_cookies_profile_id
    ON cookies(profile_id)
    WHERE profile_id IS NOT NULL
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_cookies_pool_id
    ON cookies(pool_id)
    WHERE pool_id IS NOT NULL
    """,
    """
    CREATE TABLE IF NOT EXISTS session_runs (
        id TEXT PRIMARY KEY,
        status TEXT NOT NULL,
        engine TEXT NOT NULL,
        headless INTEGER NOT NULL,
        launch_mode TEXT NOT NULL,
        cdp_endpoint TEXT,
        ws_endpoint TEXT,
        endpoint_label TEXT,
        profile_id TEXT,
        script_name TEXT,
        target_url TEXT,
        vpn_worker_index INTEGER,
        egress_ip TEXT,
        egress_country TEXT,
        egress_city TEXT,
        proxy_redacted TEXT,
        started_at INTEGER NOT NULL,
        ended_at INTEGER,
        bytes_tx INTEGER NOT NULL DEFAULT 0,
        bytes_rx INTEGER NOT NULL DEFAULT 0,
        requests_count INTEGER NOT NULL DEFAULT 0,
        errors_count INTEGER NOT NULL DEFAULT 0,
        blocks_count INTEGER NOT NULL DEFAULT 0,
        rotations_count INTEGER NOT NULL DEFAULT 0,
        screenshots_count INTEGER NOT NULL DEFAULT 0,
        downloads_count INTEGER NOT NULL DEFAULT 0,
        error_message TEXT
    )
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_session_runs_status_started
    ON session_runs(status, started_at DESC)
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_session_runs_profile_id
    ON session_runs(profile_id)
    """,
    """
    CREATE TABLE IF NOT EXISTS metric_samples (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        ts INTEGER NOT NULL,
        session_id TEXT,
        resolution_sec INTEGER NOT NULL DEFAULT 5,
        bytes_per_sec_tx REAL NOT NULL DEFAULT 0.0,
        bytes_per_sec_rx REAL NOT NULL DEFAULT 0.0,
        bytes_tx_total INTEGER NOT NULL DEFAULT 0,
        bytes_rx_total INTEGER NOT NULL DEFAULT 0,
        bytes_tx_delta INTEGER NOT NULL DEFAULT 0,
        bytes_rx_delta INTEGER NOT NULL DEFAULT 0,
        requests_delta INTEGER NOT NULL DEFAULT 0,
        errors_delta INTEGER NOT NULL DEFAULT 0,
        blocks_delta INTEGER NOT NULL DEFAULT 0,
        avg_latency_ms REAL NOT NULL DEFAULT 0.0,
        p95_latency_ms REAL NOT NULL DEFAULT 0.0,
        active_sessions INTEGER NOT NULL DEFAULT 0,
        healthy_exits INTEGER NOT NULL DEFAULT 0
    )
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_metric_samples_ts_res
    ON metric_samples(resolution_sec, ts DESC)
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_metric_samples_session_ts
    ON metric_samples(session_id, ts DESC)
    """,
    """
    CREATE TABLE IF NOT EXISTS rotation_events (
        id TEXT PRIMARY KEY,
        ts INTEGER NOT NULL,
        session_id TEXT,
        trigger TEXT NOT NULL,
        from_worker INTEGER,
        to_worker INTEGER,
        from_ip TEXT,
        to_ip TEXT,
        country TEXT,
        city TEXT,
        success INTEGER NOT NULL DEFAULT 1,
        error TEXT
    )
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_rotation_events_ts
    ON rotation_events(ts DESC)
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_rotation_events_session_ts
    ON rotation_events(session_id, ts DESC)
    """,
    """
    CREATE TABLE IF NOT EXISTS qa_runs (
        id TEXT PRIMARY KEY,
        kind TEXT NOT NULL,
        label TEXT NOT NULL,
        status TEXT NOT NULL,
        engine TEXT NOT NULL,
        headless INTEGER NOT NULL,
        proxy_mode TEXT NOT NULL,
        loop_enabled INTEGER NOT NULL DEFAULT 0,
        loop_interval_sec INTEGER NOT NULL DEFAULT 0,
        cycle_count INTEGER NOT NULL DEFAULT 0,
        started_at INTEGER NOT NULL,
        ended_at INTEGER,
        params_json TEXT NOT NULL,
        summary_json TEXT NOT NULL DEFAULT '{}',
        artifact_dir TEXT NOT NULL,
        session_ids_json TEXT NOT NULL DEFAULT '[]',
        error_message TEXT
    )
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_qa_runs_status_started
    ON qa_runs(status, started_at DESC)
    """,
)


class DatabaseManager:
    """Manages SQLite WAL connections, migrations, and retention pruning."""

    def __init__(self, db_path: Union[str, Path]) -> None:
        self.db_path = Path(db_path)
        self._conn: Optional[aiosqlite.Connection] = None
        self._write_lock = asyncio.Lock()

    async def _configure_connection(self, conn: aiosqlite.Connection) -> None:
        conn.row_factory = aiosqlite.Row
        await conn.execute("PRAGMA journal_mode = WAL;")
        await conn.execute("PRAGMA synchronous = NORMAL;")
        await conn.execute("PRAGMA foreign_keys = ON;")
        await conn.execute("PRAGMA busy_timeout = 5000;")

    async def connect(self) -> aiosqlite.Connection:
        if self._conn is not None:
            return self._conn
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        conn = await aiosqlite.connect(str(self.db_path))
        await self._configure_connection(conn)
        self._conn = conn
        return conn

    async def init_db(self) -> None:
        async with self._write_lock:
            conn = await self.connect()
            for stmt in SCHEMA_STATEMENTS:
                await conn.execute(stmt)
            await self._apply_migrations(conn)
            await conn.commit()

    async def _apply_migrations(self, conn: aiosqlite.Connection) -> None:
        cur = await conn.execute("SELECT MAX(version) AS max_ver FROM schema_migrations")
        row = await cur.fetchone()
        current_ver = int(row["max_ver"]) if row and row["max_ver"] is not None else 0

        if current_ver < 1:
            await conn.execute(
                "INSERT OR IGNORE INTO schema_migrations (version, applied_at) VALUES (?, ?)",
                (1, int(time.time())),
            )

        # Ensure explicit throughput columns exist on pre-existing metric_samples tables
        cur = await conn.execute("PRAGMA table_info(metric_samples)")
        cols = {r["name"] for r in await cur.fetchall()}
        if "bytes_per_sec_tx" not in cols:
            await conn.execute(
                "ALTER TABLE metric_samples ADD COLUMN bytes_per_sec_tx REAL NOT NULL DEFAULT 0.0"
            )
        if "bytes_per_sec_rx" not in cols:
            await conn.execute(
                "ALTER TABLE metric_samples ADD COLUMN bytes_per_sec_rx REAL NOT NULL DEFAULT 0.0"
            )

    @asynccontextmanager
    async def read_connection(self) -> AsyncIterator[aiosqlite.Connection]:
        conn = await self.connect()
        yield conn

    @asynccontextmanager
    async def write_connection(self) -> AsyncIterator[aiosqlite.Connection]:
        async with self._write_lock:
            conn = await self.connect()
            try:
                yield conn
                await conn.commit()
            except Exception:
                await conn.rollback()
                raise

    async def fetchone(self, query: str, params: Iterable[Any] = ()) -> Optional[aiosqlite.Row]:
        conn = await self.connect()
        cur = await conn.execute(query, tuple(params))
        return await cur.fetchone()

    async def fetchall(self, query: str, params: Iterable[Any] = ()) -> list[aiosqlite.Row]:
        conn = await self.connect()
        cur = await conn.execute(query, tuple(params))
        rows = await cur.fetchall()
        return list(rows)

    async def execute(self, query: str, params: Iterable[Any] = ()) -> int:
        async with self.write_connection() as conn:
            cur = await conn.execute(query, tuple(params))
            return cur.rowcount

    async def executemany(self, query: str, seq_of_params: Iterable[Iterable[Any]]) -> int:
        async with self.write_connection() as conn:
            cur = await conn.executemany(query, [tuple(p) for p in seq_of_params])
            return cur.rowcount

    async def get_app_config(self, key: str = "app_config") -> Optional[str]:
        row = await self.fetchone("SELECT value_json FROM app_configs WHERE key = ?", (key,))
        return str(row["value_json"]) if row else None

    async def set_app_config(self, key: str, value_json: str) -> None:
        now = int(time.time())
        await self.execute(
            """
            INSERT INTO app_configs (key, value_json, updated_at)
            VALUES (?, ?, ?)
            ON CONFLICT(key) DO UPDATE SET
                value_json = excluded.value_json,
                updated_at = excluded.updated_at
            """,
            (key, value_json, now),
        )

    async def prune_retention(self, retention_days: int = 14) -> dict[str, int]:
        """Prune telemetry, rotation history, and finished session rows older than retention_days."""
        cutoff = int(time.time()) - (max(1, int(retention_days)) * 86400)
        async with self.write_connection() as conn:
            c1 = await conn.execute("DELETE FROM metric_samples WHERE ts < ?", (cutoff,))
            c2 = await conn.execute("DELETE FROM rotation_events WHERE ts < ?", (cutoff,))
            c3 = await conn.execute(
                "DELETE FROM session_runs WHERE status != 'running' AND COALESCE(ended_at, started_at) < ?",
                (cutoff,),
            )
            return {
                "metric_samples_deleted": max(0, c1.rowcount),
                "rotation_events_deleted": max(0, c2.rowcount),
                "session_runs_deleted": max(0, c3.rowcount),
            }

    async def close(self) -> None:
        async with self._write_lock:
            if self._conn is not None:
                await self._conn.close()
                self._conn = None


__all__ = [
    "SCHEMA_STATEMENTS",
    "SCHEMA_VERSION",
    "DatabaseManager",
]
