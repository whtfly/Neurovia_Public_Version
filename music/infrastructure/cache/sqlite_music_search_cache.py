"""Search-result RAM/SQLite cache operations."""

from __future__ import annotations

import hashlib
import json
import math
import sqlite3
import time
from typing import Any

from music.domain.results.provider_outcome import ProviderOutcome, ProviderStatus
from music.domain.text_normalization import normalize_text
from music.infrastructure.cache.music_cache_common import (
    _TRACK_FIELDS,
    _normalize_query,
    logger,
)


class SQLiteMusicSearchCacheMixin:
    """Persist and retrieve bounded provider search-result payloads."""

    @staticmethod
    def _key(provider: str, query: str, max_results: int = 10) -> str:
        """Build a raw-result key independent of the caller's display limit."""
        raw = f"{provider}\0{normalize_text(query)}"
        return hashlib.sha256(raw.encode("utf-8")).hexdigest()

    @staticmethod
    def _legacy_key(provider: str, query: str, max_results: int) -> str:
        """Read rows written before max_results was removed from the cache key."""
        raw = f"{provider}\0{_normalize_query(query)}\0{int(max_results)}"
        return hashlib.sha256(raw.encode("utf-8")).hexdigest()

    @staticmethod
    def _safe_track(track: dict[str, Any]) -> dict[str, Any]:
        safe: dict[str, Any] = {}
        for field in _TRACK_FIELDS:
            if field not in track:
                continue
            value = track[field]
            if isinstance(value, float) and not math.isfinite(value):
                continue
            if value is None or isinstance(value, (str, int, float, bool)):
                safe[field] = value
            elif field in {"raw_metadata", "_query_terms"} and isinstance(value, dict):
                safe[field] = {
                    str(key): item
                    for key, item in value.items()
                    if isinstance(item, (str, int, float, bool, type(None)))
                    and not (isinstance(item, float) and not math.isfinite(item))
                }
            else:
                safe[field] = str(value)[:500]
        return safe

    def _remember(
        self,
        key: str,
        payload: str,
        expires_at: float,
        *,
        preserve_existing: bool = False,
    ) -> None:
        size = len(payload.encode("utf-8"))
        if size > self.max_memory_bytes:
            with self._lock:
                previous = self._memory.get(key)
                if (
                    preserve_existing
                    and previous is not None
                    and previous[0] > time.time()
                ):
                    self._memory.move_to_end(key)
                    return
                previous = self._memory.pop(key, None)
                if previous is not None:
                    self._memory_size -= previous[2]
            return
        with self._lock:
            previous = self._memory.get(key)
            if preserve_existing and previous is not None and previous[0] > time.time():
                self._memory.move_to_end(key)
                return
            previous = self._memory.pop(key, None)
            if previous is not None:
                self._memory_size -= previous[2]
            self._memory[key] = (expires_at, payload, size)
            self._memory_size += size
            while self._memory_size > self.max_memory_bytes and self._memory:
                _old_key, (_expiry, _payload, old_size) = self._memory.popitem(
                    last=False
                )
                self._memory_size -= old_size

    def get_search(
        self,
        provider: str,
        query: str,
        max_results: int,
    ) -> list[dict] | None:
        """Возвращает сохранённые результаты музыкального поиска."""
        key = self._key(provider, query, max_results)
        legacy_key = self._legacy_key(provider, query, max_results)
        now = time.time()
        with self._lock:
            cached = self._memory.get(key)
            if cached is not None:
                expires_at, payload, size = cached
                if expires_at > now:
                    self._memory.move_to_end(key)
                    decoded = json.loads(payload)
                    return (
                        decoded[:max_results]
                        if isinstance(decoded, list)
                        and all(isinstance(item, dict) for item in decoded)
                        else None
                    )
                self._memory.pop(key, None)
                self._memory_size -= size

        connection = None
        try:
            connection = self._connect()
            row = connection.execute(
                """
                SELECT payload, expires_at, outcome_status
                FROM music_search_cache
                WHERE cache_key IN (?, ?)
                ORDER BY CASE cache_key WHEN ? THEN 0 ELSE 1 END
                LIMIT 1
                """,
                (key, legacy_key, key),
            ).fetchone()
            if row is None:
                return None
            payload, expires_at, outcome_status = row
            if expires_at <= now or outcome_status != "ok":
                return None
            decoded = json.loads(payload)
            if not isinstance(decoded, list) or not all(
                isinstance(item, dict) for item in decoded
            ):
                logger.debug("Ignoring malformed music search cache payload.")
                return None
            self._remember(key, payload, expires_at, preserve_existing=True)
            # Reconcile the disk snapshot under the same write lock as
            # set_search/delete_lyrics_record. Otherwise a delete can commit
            # after the first SELECT and the stale reader can repopulate RAM.
            initial_payload = payload
            with self._write_lock:
                latest = connection.execute(
                    """
                    SELECT payload, expires_at, outcome_status
                    FROM music_search_cache
                    WHERE cache_key IN (?, ?)
                    ORDER BY CASE cache_key WHEN ? THEN 0 ELSE 1 END
                    LIMIT 1
                    """,
                    (key, legacy_key, key),
                ).fetchone()
                now = time.time()
                with self._lock:
                    cached = self._memory.get(key)
                    cached_is_newer = (
                        cached is not None
                        and cached[0] > now
                        and cached[1] != initial_payload
                    )
                    if latest is None or latest[1] <= now or latest[2] != "ok":
                        if cached_is_newer:
                            self._memory.move_to_end(key)
                            payload = cached[1]
                        else:
                            if cached is not None and (
                                cached[0] <= now or cached[1] == initial_payload
                            ):
                                self._memory.pop(key, None)
                                self._memory_size -= cached[2]
                            return None
                    elif cached_is_newer:
                        self._memory.move_to_end(key)
                        payload = cached[1]
                    else:
                        payload = latest[0]
                        if cached is not None and cached[1] == initial_payload:
                            self._memory.pop(key, None)
                            self._memory_size -= cached[2]
                if (
                    latest is not None
                    and latest[1] > now
                    and latest[2] == "ok"
                    and not cached_is_newer
                ):
                    self._remember(
                        key,
                        latest[0],
                        latest[1],
                        preserve_existing=False,
                    )
            decoded = json.loads(payload)
            return (
                decoded[:max_results]
                if isinstance(decoded, list)
                and all(isinstance(item, dict) for item in decoded)
                else None
            )
        except (sqlite3.Error, ValueError, TypeError):
            logger.warning(
                "Music disk cache read failed; performing a fresh search.",
                exc_info=True,
            )
            return None
        finally:
            if connection is not None:
                connection.close()

    def get_search_outcome(
        self, provider: str, query: str, max_results: int = 10
    ) -> ProviderOutcome | None:
        """Return a cached positive or confirmed EMPTY outcome."""
        key = self._key(provider, query, max_results)
        legacy_key = self._legacy_key(provider, query, max_results)
        connection = None
        try:
            connection = self._connect()
            row = connection.execute(
                """
                SELECT payload, expires_at, outcome_status
                FROM music_search_cache
                WHERE cache_key IN (?, ?)
                ORDER BY CASE cache_key WHEN ? THEN 0 ELSE 1 END
                LIMIT 1
                """,
                (key, legacy_key, key),
            ).fetchone()
            if row is None:
                return None
            payload, expires_at, outcome_status = row
            if expires_at <= time.time():
                return None
            if outcome_status == "empty":
                return ProviderOutcome.empty(provider)
            if outcome_status != "ok":
                return None
            decoded = json.loads(payload)
            if not isinstance(decoded, list) or not all(
                isinstance(item, dict) for item in decoded
            ):
                return None
            return ProviderOutcome.ok(provider, decoded[:max_results])
        except (sqlite3.Error, ValueError, TypeError):
            logger.warning("Music typed cache read failed.", exc_info=True)
            return None
        finally:
            if connection is not None:
                connection.close()

    def set_negative_search(
        self,
        provider: str,
        query: str,
        *,
        status: ProviderStatus,
        ttl_seconds: int = 240,
    ) -> bool:
        """Persist a short negative entry only for a confirmed EMPTY outcome."""
        if status is not ProviderStatus.EMPTY or ttl_seconds <= 0:
            return False
        normalized_query = normalize_text(query)
        if not provider.strip() or not normalized_query:
            return False
        key = self._key(provider, query, 10)
        now = time.time()
        expires_at = now + max(180, min(int(ttl_seconds), 300))
        query_hash = hashlib.sha256(normalized_query.encode("utf-8")).hexdigest()
        connection = None
        try:
            with self._write_lock:
                connection = self._connect()
                connection.execute("BEGIN IMMEDIATE")
                connection.execute(
                    """
                    INSERT OR REPLACE INTO music_search_cache (
                        cache_key, provider, query, max_results, payload,
                        created_at, expires_at, size_bytes, outcome_status
                    ) VALUES (?, ?, ?, 10, '[]', ?, ?, 2, 'empty')
                    """,
                    (key, provider, query_hash, now, expires_at),
                )
                connection.commit()
                with self._lock:
                    previous = self._memory.pop(key, None)
                    if previous is not None:
                        self._memory_size -= previous[2]
            return True
        except sqlite3.Error:
            logger.warning("Music negative cache write failed.", exc_info=True)
            return False
        finally:
            if connection is not None:
                connection.close()

    def set_search(
        self,
        provider: str,
        query: str,
        max_results: int,
        results: list[dict],
        *,
        ttl_seconds: int | None = None,
    ) -> None:
        """Сохраняет результаты музыкального поиска в кэше."""
        if not results:
            return
        safe_results = [
            self._safe_track(item) for item in results[:10] if isinstance(item, dict)
        ]
        if not safe_results:
            return

        payload = json.dumps(
            safe_results,
            ensure_ascii=False,
            separators=(",", ":"),
        )
        now = time.time()
        expires_at = now + (
            self.default_ttl_seconds if ttl_seconds is None else max(1, ttl_seconds)
        )
        key = self._key(provider, query, max_results)
        connection = None
        try:
            # Serialize the RAM update and SQLite commit as one logical write.
            # RAM is updated first so it remains available if SQLite fails.
            with self._write_lock:
                self._remember(key, payload, expires_at)
                connection = self._connect()
                connection.execute("BEGIN IMMEDIATE")
                query_hash = hashlib.sha256(
                    normalize_text(query).encode("utf-8")
                ).hexdigest()
                connection.execute(
                    """
                    INSERT OR REPLACE INTO music_search_cache (
                        cache_key, provider, query, max_results, payload,
                        created_at, expires_at, size_bytes, outcome_status
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'ok')
                    """,
                    (
                        key,
                        provider,
                        query_hash,
                        10,
                        payload,
                        now,
                        expires_at,
                        len(payload.encode("utf-8")),
                    ),
                )
                self._upsert_tracks(connection, safe_results, now)
                connection.commit()
        except sqlite3.Error:
            logger.warning(
                "Music disk cache write failed; RAM cache remains available.",
                exc_info=True,
            )
        finally:
            if connection is not None:
                connection.close()
