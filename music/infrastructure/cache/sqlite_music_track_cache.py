"""Track metadata and lyrics-record cache operations."""

from __future__ import annotations

import hashlib
import sqlite3
import time
from typing import Any

from music.infrastructure.cache.music_cache_common import logger


class SQLiteMusicTrackCacheMixin:
    """Persist track metadata and provider-specific lyric records."""

    @staticmethod
    def _telegram_file_cache_key(
        provider: str, track_identity: str, quality: str
    ) -> str:
        """Build an opaque key scoped to provider, track identity, and quality."""
        normalized = "\0".join(
            (
                provider.strip().casefold(),
                track_identity.strip(),
                quality.strip().casefold(),
            )
        )
        return hashlib.sha256(normalized.encode("utf-8")).hexdigest()

    def set_telegram_file_id(
        self, provider: str, track_identity: str, quality: str, file_id: str
    ) -> bool:
        """Persist a Telegram file_id after a confirmed audio upload."""
        values = (provider, track_identity, quality, file_id)
        if any(not isinstance(value, str) or not value.strip() for value in values):
            return False
        provider, track_identity, quality, file_id = (value.strip() for value in values)
        if (
            len(provider) > 80
            or len(track_identity) > 2048
            or len(quality) > 80
            or len(file_id) > 4096
        ):
            return False
        key = self._telegram_file_cache_key(provider, track_identity, quality)
        identity_digest = hashlib.sha256(track_identity.encode("utf-8")).hexdigest()
        connection = None
        try:
            with self._write_lock:
                connection = self._connect()
                connection.execute("BEGIN IMMEDIATE")
                connection.execute(
                    """
                    INSERT INTO music_telegram_file_cache (
                        cache_key, provider, track_identity, quality, file_id, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?)
                    ON CONFLICT(cache_key) DO UPDATE SET
                        file_id=excluded.file_id,
                        updated_at=excluded.updated_at
                    """,
                    (key, provider, identity_digest, quality, file_id, time.time()),
                )
                connection.commit()
            return True
        except sqlite3.Error:
            logger.warning("Telegram music file_id cache write failed.", exc_info=True)
            return False
        finally:
            if connection is not None:
                connection.close()

    def get_telegram_file_id(
        self, provider: str, track_identity: str, quality: str
    ) -> str | None:
        """Return a cached Telegram file_id for one provider/track/quality key."""
        if not all(
            isinstance(value, str) and value.strip()
            for value in (provider, track_identity, quality)
        ):
            return None
        key = self._telegram_file_cache_key(provider, track_identity, quality)
        connection = None
        try:
            connection = self._connect()
            row = connection.execute(
                "SELECT file_id FROM music_telegram_file_cache WHERE cache_key = ?",
                (key,),
            ).fetchone()
            return str(row[0]) if row and row[0] else None
        except sqlite3.Error:
            logger.debug("Telegram music file_id cache lookup failed.", exc_info=True)
            return None
        finally:
            if connection is not None:
                connection.close()

    def delete_telegram_file_id(
        self, provider: str, track_identity: str, quality: str
    ) -> bool:
        """Invalidate a rejected Telegram file_id without affecting other variants."""
        if not all(
            isinstance(value, str) and value.strip()
            for value in (provider, track_identity, quality)
        ):
            return False
        key = self._telegram_file_cache_key(provider, track_identity, quality)
        connection = None
        try:
            with self._write_lock:
                connection = self._connect()
                connection.execute(
                    "DELETE FROM music_telegram_file_cache WHERE cache_key = ?",
                    (key,),
                )
                connection.commit()
            return True
        except sqlite3.Error:
            logger.warning(
                "Telegram music file_id cache invalidation failed.", exc_info=True
            )
            return False
        finally:
            if connection is not None:
                connection.close()

    def set_lyrics_record(
        self,
        track_id: str | int,
        record: dict[str, Any],
        *,
        ttl_seconds: int = 24 * 60 * 60,
    ) -> None:
        """Сохраняет текст песни от внешнего источника в существующую таблицу поискового кэша."""
        identity = str(track_id or "").strip()
        if not identity or not isinstance(record, dict):
            return
        payload = dict(record)
        payload["track_id"] = identity
        payload["source"] = str(payload.get("provider") or "LRCLIB")
        self.set_search(
            "lrclib_lyrics",
            identity,
            1,
            [payload],
            ttl_seconds=ttl_seconds,
        )

    def get_lyrics_record(self, track_id: str | int) -> dict[str, Any] | None:
        """Ищет сохранённый текст песни по ID трека во внешнем источнике."""
        identity = str(track_id or "").strip()
        if not identity:
            return None
        records = self.get_search("lrclib_lyrics", identity, 1)
        if not records:
            return None
        record = records[0]
        return record if isinstance(record, dict) else None

    def _upsert_tracks(
        self,
        connection: sqlite3.Connection,
        results: list[dict[str, Any]],
        now: float,
    ) -> None:
        for item in results:
            provider = str(item.get("source") or "unknown")
            if provider.upper() in {"LRCLIB", "GENIUS"}:
                continue
            track_id = str(item.get("track_id") or "")
            url = str(item.get("url") or "")
            if not url and not track_id:
                continue
            identity = track_id or url
            if not identity:
                continue
            track_key = hashlib.sha256(
                f"{provider}\0{identity}".encode("utf-8")
            ).hexdigest()
            connection.execute(
                """
                INSERT INTO music_track_metadata (
                    track_key, provider, track_id, title, artist, url, duration,
                    channel, channel_id, view_count, like_count, upload_date,
                    published_timestamp, live_status, version_type,
                    originality_score, ranking_score, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(track_key) DO UPDATE SET
                    title=excluded.title,
                    artist=COALESCE(NULLIF(excluded.artist, ''), music_track_metadata.artist),
                    url=excluded.url,
                    duration=COALESCE(excluded.duration, music_track_metadata.duration),
                    channel=COALESCE(excluded.channel, music_track_metadata.channel),
                    channel_id=COALESCE(excluded.channel_id, music_track_metadata.channel_id),
                    view_count=COALESCE(excluded.view_count, music_track_metadata.view_count),
                    like_count=COALESCE(excluded.like_count, music_track_metadata.like_count),
                    upload_date=COALESCE(excluded.upload_date, music_track_metadata.upload_date),
                    published_timestamp=COALESCE(excluded.published_timestamp, music_track_metadata.published_timestamp),
                    live_status=COALESCE(excluded.live_status, music_track_metadata.live_status),
                    version_type=excluded.version_type,
                    originality_score=excluded.originality_score,
                    ranking_score=excluded.ranking_score,
                    updated_at=excluded.updated_at
                """,
                (
                    track_key,
                    provider,
                    track_id or None,
                    str(item.get("title") or "Без названия")[:500],
                    (str(item.get("artist") or "").strip()[:300] or None),
                    url[:2000],
                    item.get("duration"),
                    item.get("channel"),
                    item.get("channel_id"),
                    item.get("view_count"),
                    item.get("like_count"),
                    item.get("upload_date"),
                    item.get("published_timestamp"),
                    item.get("live_status"),
                    item.get("version_type"),
                    item.get("originality_score"),
                    item.get("ranking_score"),
                    now,
                ),
            )

    def get_track_metadata(
        self,
        provider: str,
        *,
        track_id: str | None = None,
        url: str | None = None,
        max_age_seconds: int = 7 * 24 * 60 * 60,
    ) -> dict[str, Any] | None:
        """Возвращает сохранённые метаданные трека либо None, если записи нет."""
        identity = track_id or url
        if not identity:
            return None
        track_key = hashlib.sha256(
            f"{provider}\0{identity}".encode("utf-8")
        ).hexdigest()
        connection = None
        try:
            connection = self._connect()
            row = connection.execute(
                """
                SELECT title, artist, url, duration, channel, channel_id,
                       view_count, like_count, upload_date, published_timestamp,
                       live_status, version_type, originality_score, ranking_score,
                       updated_at
                FROM music_track_metadata
                WHERE track_key = ?
                """,
                (track_key,),
            ).fetchone()
            if row is None:
                return None
            if time.time() - row[-1] > max_age_seconds:
                return None
            fields = (
                "title",
                "artist",
                "url",
                "duration",
                "channel",
                "channel_id",
                "view_count",
                "like_count",
                "upload_date",
                "published_timestamp",
                "live_status",
                "version_type",
                "originality_score",
                "ranking_score",
            )
            return dict(zip(fields, row[:-1]))
        except sqlite3.Error:
            logger.debug("Music track metadata cache lookup failed.", exc_info=True)
            return None
        finally:
            if connection is not None:
                connection.close()

    def delete_lyrics_record(self, track_id: str | int) -> None:
        """Delete one LRCLIB/Genius lyric record from RAM and SQLite search cache."""
        identity = str(track_id or "").strip()
        if not identity:
            return
        key = self._key("lrclib_lyrics", identity, 1)
        legacy_key = self._legacy_key("lrclib_lyrics", identity, 1)
        connection = None
        try:
            # Serialize invalidation with set_search so RAM and SQLite observe
            # the same write order. Removing from RAM before this lock allowed
            # a concurrent set_search to repopulate RAM before the disk DELETE.
            with self._write_lock:
                with self._lock:
                    previous = self._memory.pop(key, None)
                    if previous is not None:
                        self._memory_size -= previous[2]
                connection = self._connect()
                connection.execute("BEGIN IMMEDIATE")
                connection.execute(
                    "DELETE FROM music_search_cache WHERE cache_key IN (?, ?)",
                    (key, legacy_key),
                )
                connection.commit()
        except sqlite3.Error:
            logger.warning("Lyrics cache invalidation failed.", exc_info=True)
        finally:
            if connection is not None:
                connection.close()
