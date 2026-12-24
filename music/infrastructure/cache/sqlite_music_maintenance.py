"""SQLite music cache pruning and lifecycle operations."""

from __future__ import annotations

import sqlite3
import time

from music.infrastructure.cache.music_cache_common import logger


class SQLiteMusicMaintenanceMixin:
    """Prune expired and oversized SQLite music cache entries."""

    def _prune(self, connection: sqlite3.Connection, now: float) -> None:
        connection.execute(
            "DELETE FROM music_search_cache WHERE expires_at <= ?",
            (now,),
        )
        connection.execute(
            "DELETE FROM music_track_metadata WHERE updated_at <= ?",
            (now - 7 * 24 * 60 * 60,),
        )
        connection.execute(
            "DELETE FROM artist_popular_cache WHERE expires_at <= ?",
            (now,),
        )
        telegram_file_count = connection.execute(
            "SELECT COUNT(*) FROM music_telegram_file_cache"
        ).fetchone()[0]
        telegram_file_excess = max(0, telegram_file_count - 100_000)
        if telegram_file_excess:
            connection.execute(
                """
                DELETE FROM music_telegram_file_cache
                WHERE cache_key IN (
                    SELECT cache_key FROM music_telegram_file_cache
                    ORDER BY updated_at ASC LIMIT ?
                )
                """,
                (telegram_file_excess,),
            )

        track_count = connection.execute(
            "SELECT COUNT(*) FROM music_track_metadata"
        ).fetchone()[0]
        excess = max(0, track_count - self.max_track_records)
        if excess:
            connection.execute(
                """
                DELETE FROM music_track_metadata
                WHERE track_key IN (
                    SELECT track_key FROM music_track_metadata
                    ORDER BY updated_at ASC LIMIT ?
                )
                """,
                (excess,),
            )

        target_size = int(self.max_db_bytes * 0.9)

        def logical_size() -> int:
            """Return the approximate stored payload size for all cache tables."""
            search_bytes = connection.execute(
                "SELECT COALESCE(SUM(size_bytes), 0) FROM music_search_cache"
            ).fetchone()[0]
            track_bytes = connection.execute(
                """
                SELECT COALESCE(SUM(
                    length(CAST(title AS BLOB))
                    + length(CAST(COALESCE(artist, '') AS BLOB))
                    + length(CAST(COALESCE(url, '') AS BLOB))
                    + length(CAST(COALESCE(channel, '') AS BLOB))
                    + length(CAST(COALESCE(channel_id, '') AS BLOB)) + 256
                ), 0)
                FROM music_track_metadata
                """
            ).fetchone()[0]
            popular_bytes = connection.execute(
                """
                SELECT COALESCE(SUM(
                    length(CAST(artist AS BLOB))
                    + length(CAST(tracks_json AS BLOB)) + 128
                ), 0)
                FROM artist_popular_cache
                """
            ).fetchone()[0]
            telegram_file_bytes = connection.execute(
                """
                SELECT COALESCE(SUM(
                    length(CAST(provider AS BLOB))
                    + length(CAST(track_identity AS BLOB))
                    + length(CAST(quality AS BLOB))
                    + length(CAST(file_id AS BLOB)) + 128
                ), 0)
                FROM music_telegram_file_cache
                """
            ).fetchone()[0]
            return int(search_bytes + track_bytes + popular_bytes + telegram_file_bytes)

        # A maintenance pass must have a hard upper bound even if concurrent
        # writers or unusually large rows prevent the logical target being met.
        max_prune_batches = 1000
        for _ in range(max_prune_batches):
            if logical_size() <= target_size:
                break
            deleted = connection.execute(
                """
                DELETE FROM music_search_cache
                WHERE cache_key IN (
                    SELECT cache_key FROM music_search_cache
                    ORDER BY created_at ASC LIMIT 100
                )
                """
            ).rowcount
            if not deleted:
                deleted = connection.execute(
                    """
                    DELETE FROM music_track_metadata
                    WHERE track_key IN (
                        SELECT track_key FROM music_track_metadata
                        ORDER BY updated_at ASC LIMIT 100
                    )
                    """
                ).rowcount
            if not deleted:
                deleted = connection.execute(
                    """
                    DELETE FROM artist_popular_cache
                    WHERE normalized_artist IN (
                        SELECT normalized_artist FROM artist_popular_cache
                        ORDER BY created_at ASC LIMIT 100
                    )
                    """
                ).rowcount
            if not deleted:
                deleted = connection.execute(
                    """
                    DELETE FROM music_telegram_file_cache
                    WHERE cache_key IN (
                        SELECT cache_key FROM music_telegram_file_cache
                        ORDER BY updated_at ASC LIMIT 100
                    )
                    """
                ).rowcount
            if not deleted:
                break
        else:
            remaining_size = logical_size()
            if remaining_size > target_size:
                logger.warning(
                    "[MUSIC][CACHE][PRUNE_LIMIT_REACHED] remaining_bytes=%s target_bytes=%s batches=%s",
                    remaining_size,
                    target_size,
                    max_prune_batches,
                )

    def maintenance(self) -> bool:
        """Удаляет просроченные записи и ограничивает размер дискового кэша вне hot path."""
        now = time.time()
        connection = None
        try:
            with self._write_lock:
                connection = self._connect()
                connection.execute("BEGIN IMMEDIATE")
                self._prune(connection, now)
                connection.commit()
                # INCREMENTAL auto-vacuum is configured during initialization.
                # Reclaim a bounded amount of free pages without a full VACUUM.
                connection.execute("PRAGMA incremental_vacuum(256)")
            logger.info("[MUSIC][CACHE][MAINTENANCE] completed")
            return True
        except sqlite3.Error:
            if connection is not None and connection.in_transaction:
                connection.rollback()
            logger.error(
                "[MUSIC][CACHE][MAINTENANCE] failed; cache remains available",
                exc_info=True,
            )
            return False
        except BaseException:
            if connection is not None and connection.in_transaction:
                connection.rollback()
            raise
        finally:
            if connection is not None:
                connection.close()
            self._prune_memory(now)

    def _prune_memory(self, now: float) -> None:
        """Remove expired RAM entries and keep the byte counter consistent."""
        with self._lock:
            expired_keys = [
                key
                for key, (expires_at, _payload, _size) in self._memory.items()
                if expires_at <= now
            ]
            for key in expired_keys:
                _expires_at, _payload, size = self._memory.pop(key)
                self._memory_size -= size

    def close(self) -> None:
        """Освобождает состояние кэша в памяти; соединения SQLite создаются на каждую операцию."""
        with self._lock:
            self._memory.clear()
            self._memory_size = 0
