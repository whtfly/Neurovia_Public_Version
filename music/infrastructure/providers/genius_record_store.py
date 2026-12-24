"""Persistent and provider-backed lyric record retrieval helpers."""

import logging
import threading
from copy import deepcopy
from typing import Any

import requests

from music.domain.models.search_deadline import SearchDeadline
from music.infrastructure.cache.single_flight import (
    SingleFlightCancelled,
    SingleFlightTimeout,
)

logger = logging.getLogger("music.provider")


class LyricsRecordStoreMixin:
    """Read complete lyric records from cache and LRCLIB."""

    def get_lyrics_record(
        self,
        track_id: str | int,
        *,
        cancel_event: threading.Event | None = None,
        deadline: SearchDeadline | None = None,
    ) -> dict[str, Any] | None:
        """Coalesce identical full-lyrics lookups by stable track identity."""
        identity = str(track_id or "").strip()
        if not identity:
            return None
        operation_deadline = deadline or SearchDeadline.after(15.0)
        try:
            if cancel_event is not None:
                # Do not let one caller's cancellation control shared provider work.
                result = self._get_lyrics_record_uncached(
                    identity,
                    cancel_event=cancel_event,
                    deadline=operation_deadline,
                )
                return deepcopy(result)
            result = self._single_flight.do(
                ("lyrics-record", identity),
                lambda: self._get_lyrics_record_uncached(
                    identity,
                    cancel_event=None,
                    deadline=operation_deadline,
                ),
                deadline=operation_deadline,
            )
            return deepcopy(result)
        except (SingleFlightCancelled, SingleFlightTimeout):
            return None

    def _get_lyrics_record_uncached(
        self,
        track_id: str | int,
        *,
        cancel_event: threading.Event | None = None,
        deadline: SearchDeadline | None = None,
    ) -> dict[str, Any] | None:
        """Возвращает полный текст по ID, сначала проверяя общий кэш с ограниченным TTL."""
        identity = str(track_id or "").strip()
        if not identity or cancel_event is not None and cancel_event.is_set():
            return None
        if self.cache is not None:
            try:
                cached = self.cache.get_lyrics_record(identity)
                if cached is not None:
                    if self._plain_lyrics(cached) and not cached.get("instrumental"):
                        return dict(cached)
                    self.cache.delete_lyrics_record(identity)
            except Exception:
                logger.warning("Lyrics cache read failed.", exc_info=True)

        # ID Genius используются только как локальные ключи кэша Neurovia и не являются ID LRCLIB.
        if identity.startswith("g"):
            return None

        try:
            response = self._lrclib_request(
                f"https://lrclib.net/api/get/{identity}",
                cancel_event=cancel_event,
                deadline=deadline,
            )
            if response is None:
                return None
            record = response.json()
            if not isinstance(record, dict) or not self._plain_lyrics(record):
                return None
            record = {
                "id": record.get("id", identity),
                "trackName": str(record.get("trackName") or ""),
                "artistName": str(record.get("artistName") or ""),
                "albumName": str(record.get("albumName") or ""),
                "duration": record.get("duration"),
                "instrumental": bool(record.get("instrumental")),
                "plainLyrics": record.get("plainLyrics"),
                "syncedLyrics": record.get("syncedLyrics"),
                "provider": "LRCLIB",
                "source_url": f"https://lrclib.net/api/get/{identity}",
            }
            if self.cache is not None:
                try:
                    self.cache.set_lyrics_record(identity, record)
                except Exception:
                    logger.warning(
                        "LRCLIB lyric cache write failed; returning fetched record.",
                        exc_info=True,
                    )
            return record
        except (requests.RequestException, ValueError, TypeError):
            logger.warning("LRCLIB lyric payload lookup failed.", exc_info=True)
            return None
