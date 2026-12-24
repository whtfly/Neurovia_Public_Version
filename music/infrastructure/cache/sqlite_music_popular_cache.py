"""Artist Top-10 cache operations."""

from __future__ import annotations

import json
import sqlite3
import time
from typing import Any

from music.infrastructure.cache.music_cache_common import (
    _normalize_query,
    logger,
)


class SQLiteMusicPopularCacheMixin:
    """Persist and retrieve bounded Top-10 artist results."""

    def get_artist_popular(
        self,
        artist: str,
        *,
        ttl_seconds: int = 6 * 60 * 60,
    ) -> dict[str, Any] | None:
        """Возвращает сохранённые данные Top-10 исполнителя, пока действует TTL."""
        normalized = _normalize_query(artist)
        if not normalized or ttl_seconds <= 0:
            return None
        now = time.time()
        connection = None
        try:
            connection = self._connect()
            row = connection.execute(
                """
                SELECT artist, tracks_json, created_at, expires_at
                FROM artist_popular_cache
                WHERE normalized_artist = ?
                """,
                (normalized,),
            ).fetchone()
            if row is None:
                return None
            cached_artist, tracks_json, created_at, expires_at = row
            if expires_at <= now or now - created_at >= ttl_seconds:
                return None
            tracks = json.loads(tracks_json)
            if not isinstance(tracks, list):
                return None
            normalized_tracks = []
            for track in tracks[:10]:
                if not isinstance(track, dict):
                    continue
                raw_title = track.get("title")
                raw_artist = track.get("artist")
                if not isinstance(raw_title, str):
                    continue
                if raw_artist is not None and not isinstance(raw_artist, str):
                    continue
                title = raw_title.strip()[:500]
                if not title:
                    continue
                track_artist = (raw_artist or cached_artist or "").strip()[:300]
                duration = track.get("duration_seconds")
                if (
                    not isinstance(duration, int)
                    or isinstance(duration, bool)
                    or duration <= 0
                ):
                    duration = None
                normalized_track = {
                    "title": title,
                    "artist": track_artist,
                }
                if duration is not None:
                    normalized_track["duration_seconds"] = duration
                normalized_tracks.append(normalized_track)
            return {
                "artist": str(cached_artist),
                "tracks": normalized_tracks,
            }
        except (sqlite3.Error, ValueError, TypeError):
            logger.warning(
                "Artist Top-10 cache read failed; performing a fresh lookup.",
                exc_info=True,
            )
            return None
        finally:
            if connection is not None:
                connection.close()

    def set_artist_popular(
        self,
        query: str,
        artist: str,
        tracks: list[dict[str, Any]],
        *,
        ttl_seconds: int = 6 * 60 * 60,
        max_artists: int = 1000,
    ) -> None:
        """Сохраняет до десяти названий треков исполнителя с ограничением числа исполнителей."""
        normalized = _normalize_query(query)
        if (
            not normalized
            or not artist.strip()
            or not tracks
            or ttl_seconds < 1
            or max_artists < 1
        ):
            return
        safe_tracks = []
        for item in tracks[:10]:
            if not isinstance(item, dict):
                continue
            raw_title = item.get("title")
            raw_artist = item.get("artist")
            if not isinstance(raw_title, str):
                continue
            if raw_artist is not None and not isinstance(raw_artist, str):
                continue
            title = raw_title.strip()[:500]
            track_artist = (raw_artist or artist).strip()[:300]
            duration = item.get("duration_seconds")
            if (
                not isinstance(duration, int)
                or isinstance(duration, bool)
                or duration <= 0
            ):
                duration = None
            if title:
                safe_track = {
                    "title": title,
                    "artist": track_artist,
                }
                if duration is not None:
                    safe_track["duration_seconds"] = duration
                safe_tracks.append(safe_track)
        if not safe_tracks:
            return

        now = time.time()
        connection = None
        try:
            with self._write_lock:
                connection = self._connect()
                connection.execute("BEGIN IMMEDIATE")
                connection.execute(
                    """
                    INSERT INTO artist_popular_cache (
                        normalized_artist, artist, tracks_json, created_at, expires_at
                    ) VALUES (?, ?, ?, ?, ?)
                    ON CONFLICT(normalized_artist) DO UPDATE SET
                        artist=excluded.artist,
                        tracks_json=excluded.tracks_json,
                        created_at=excluded.created_at,
                        expires_at=excluded.expires_at
                    """,
                    (
                        normalized,
                        str(artist).strip()[:300],
                        json.dumps(
                            safe_tracks, ensure_ascii=False, separators=(",", ":")
                        ),
                        now,
                        now + ttl_seconds,
                    ),
                )
                connection.execute(
                    """
                    DELETE FROM artist_popular_cache
                    WHERE normalized_artist IN (
                        SELECT normalized_artist FROM artist_popular_cache
                        ORDER BY created_at DESC
                        LIMIT -1 OFFSET ?
                    )
                    """,
                    (max_artists,),
                )
                connection.commit()
        except sqlite3.Error:
            logger.warning(
                "Artist Top-10 cache write failed; continuing without persisted cache.",
                exc_info=True,
            )
        finally:
            if connection is not None:
                connection.close()

    def clear_artist_popular(self, query: str | None = None) -> None:
        """Очищает все записи Top-10 или запись одного нормализованного запроса исполнителя."""
        connection = None
        try:
            with self._write_lock:
                connection = self._connect()
                connection.execute("BEGIN IMMEDIATE")
                if query is None:
                    connection.execute("DELETE FROM artist_popular_cache")
                else:
                    connection.execute(
                        "DELETE FROM artist_popular_cache WHERE normalized_artist = ?",
                        (_normalize_query(query),),
                    )
                connection.commit()
        except sqlite3.Error:
            logger.warning("Artist Top-10 cache cleanup failed.", exc_info=True)
        finally:
            if connection is not None:
                connection.close()
