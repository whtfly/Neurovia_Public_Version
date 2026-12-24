"""Кэш музыкальных метаданных и поиска в SQLite с ограниченным LRU в памяти."""

from __future__ import annotations

import sqlite3
import threading
import time
from collections import OrderedDict
from pathlib import Path

from music.infrastructure.cache.music_cache_common import (
    _TRACK_FIELDS,
    _normalize_query,
    logger,
)
from music.infrastructure.cache.sqlite_music_search_cache import (
    SQLiteMusicSearchCacheMixin,
)
from music.infrastructure.cache.sqlite_music_track_cache import (
    SQLiteMusicTrackCacheMixin,
)
from music.infrastructure.cache.sqlite_music_popular_cache import (
    SQLiteMusicPopularCacheMixin,
)
from music.infrastructure.cache.sqlite_music_maintenance import (
    SQLiteMusicMaintenanceMixin,
)


def connect_database(
    database_path: str | Path, *, timeout: float = 5.0
) -> sqlite3.Connection:
    """Open a cache-owned SQLite connection with the shared safe PRAGMA policy."""
    if timeout <= 0:
        raise ValueError("timeout must be positive")
    connection = sqlite3.connect(
        database_path,
        timeout=timeout,
        isolation_level=None,
    )
    try:
        connection.execute(f"PRAGMA busy_timeout = {int(timeout * 1000)}")
        connection.execute("PRAGMA foreign_keys = ON")
        connection.execute("PRAGMA synchronous = NORMAL")
        connection.execute("PRAGMA temp_store = MEMORY")
        return connection
    except Exception:
        connection.close()
        raise


__all__ = [
    "SQLiteMusicCache",
    "_TRACK_FIELDS",
    "_normalize_query",
    "logger",
    "time",
]


class SQLiteMusicCache(
    SQLiteMusicSearchCacheMixin,
    SQLiteMusicTrackCacheMixin,
    SQLiteMusicPopularCacheMixin,
    SQLiteMusicMaintenanceMixin,
):
    """Сохраняет результаты поиска на диске и удерживает ограниченный по объёму LRU в памяти."""

    def __init__(
        self,
        path: str | Path,
        *,
        max_db_bytes: int = 500 * 1024 * 1024,
        max_memory_bytes: int = 48 * 1024 * 1024,
        max_track_records: int = 100_000,
        default_ttl_seconds: int = 30 * 60,
    ) -> None:
        if max_db_bytes < 1024 * 1024 or max_memory_bytes < 1024:
            raise ValueError("Music cache limits are too small")
        if max_track_records < 1 or default_ttl_seconds < 1:
            raise ValueError("Music cache limits must be positive")

        self.path = Path(path)
        self.max_db_bytes = max_db_bytes
        self.max_memory_bytes = max_memory_bytes
        self.max_track_records = max_track_records
        self.default_ttl_seconds = default_ttl_seconds
        self._lock = threading.RLock()
        self._write_lock = threading.Lock()
        self._memory: OrderedDict[str, tuple[float, str, int]] = OrderedDict()
        self._memory_size = 0

        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._initialize()

    def _connect(self) -> sqlite3.Connection:
        return connect_database(self.path, timeout=5.0)

    def _initialize(self) -> None:
        connection = connect_database(self.path, timeout=5.0)
        try:
            connection.execute("PRAGMA auto_vacuum=INCREMENTAL")
            connection.execute("PRAGMA journal_mode=WAL")
            connection.execute("PRAGMA cache_size=-1024")
            page_size = connection.execute("PRAGMA page_size").fetchone()[0]
            connection.execute(
                f"PRAGMA max_page_count={max(1, self.max_db_bytes // page_size)}"
            )
            connection.execute("BEGIN IMMEDIATE")
            schema_version = connection.execute("PRAGMA user_version").fetchone()[0]
            if schema_version > 4:
                raise RuntimeError(
                    f"Unsupported music cache schema version: {schema_version}"
                )
            connection.execute(
                """
                CREATE TABLE IF NOT EXISTS music_search_cache (
                    cache_key TEXT PRIMARY KEY,
                    provider TEXT NOT NULL,
                    query TEXT NOT NULL,
                    max_results INTEGER NOT NULL,
                    payload TEXT NOT NULL,
                    created_at REAL NOT NULL,
                    expires_at REAL NOT NULL,
                    size_bytes INTEGER NOT NULL,
                    outcome_status TEXT NOT NULL DEFAULT 'ok'
                )
                """
            )
            connection.execute(
                """
                CREATE INDEX IF NOT EXISTS idx_music_search_cache_expiry
                ON music_search_cache(expires_at)
                """
            )
            connection.execute(
                """
                CREATE INDEX IF NOT EXISTS idx_music_search_cache_created_at
                ON music_search_cache(created_at)
                """
            )
            connection.execute(
                """
                CREATE TABLE IF NOT EXISTS music_track_metadata (
                    track_key TEXT PRIMARY KEY,
                    provider TEXT NOT NULL,
                    track_id TEXT,
                    title TEXT NOT NULL,
                    artist TEXT,
                    url TEXT,
                    duration INTEGER,
                    channel TEXT,
                    channel_id TEXT,
                    view_count INTEGER,
                    like_count INTEGER,
                    upload_date TEXT,
                    published_timestamp REAL,
                    live_status TEXT,
                    version_type TEXT,
                    originality_score REAL,
                    ranking_score REAL,
                    updated_at REAL NOT NULL
                )
                """
            )
            connection.execute(
                """
                CREATE INDEX IF NOT EXISTS idx_music_track_metadata_updated
                ON music_track_metadata(updated_at)
                """
            )
            if schema_version < 2:
                connection.execute(
                    """
                    CREATE TABLE IF NOT EXISTS artist_popular_cache (
                        normalized_artist TEXT PRIMARY KEY,
                        artist TEXT NOT NULL,
                        tracks_json TEXT NOT NULL,
                        created_at REAL NOT NULL,
                        expires_at REAL NOT NULL
                    )
                    """
                )
                connection.execute(
                    """
                    CREATE INDEX IF NOT EXISTS idx_artist_popular_cache_expiry
                    ON artist_popular_cache(expires_at)
                    """
                )
                connection.execute("PRAGMA user_version=2")
            connection.execute(
                """
                CREATE INDEX IF NOT EXISTS idx_artist_popular_cache_created_at
                ON artist_popular_cache(created_at)
                """
            )
            if schema_version < 3:
                # Remove malformed legacy Genius metadata once during migration.
                connection.execute(
                    """
                    DELETE FROM music_track_metadata
                    WHERE title = 'Без названия' AND artist = ''
                    """
                )
                connection.execute("PRAGMA user_version=3")
            connection.execute(
                """
                CREATE TABLE IF NOT EXISTS music_telegram_file_cache (
                    cache_key TEXT PRIMARY KEY,
                    provider TEXT NOT NULL,
                    track_identity TEXT NOT NULL,
                    quality TEXT NOT NULL,
                    file_id TEXT NOT NULL,
                    updated_at REAL NOT NULL
                )
                """
            )
            connection.execute(
                """
                CREATE INDEX IF NOT EXISTS idx_music_telegram_file_cache_updated
                ON music_telegram_file_cache(updated_at)
                """
            )
            columns = {
                row[1]
                for row in connection.execute(
                    "PRAGMA table_info(music_search_cache)"
                ).fetchall()
            }
            if "outcome_status" not in columns:
                connection.execute(
                    "ALTER TABLE music_search_cache "
                    "ADD COLUMN outcome_status TEXT NOT NULL DEFAULT 'ok'"
                )
            connection.execute("PRAGMA user_version=4")
            connection.commit()
        except BaseException:
            if connection.in_transaction:
                connection.rollback()
            raise
        finally:
            connection.close()


# Preserve the historical import path for serialized references.
