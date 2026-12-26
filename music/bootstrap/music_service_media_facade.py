"""Media and lifecycle compatibility methods for the MusicService facade."""

from __future__ import annotations

import threading
from pathlib import Path
from typing import Callable

from music.bootstrap.music_service_media import (
    download as download_media,
    maintenance_cache,
    shutdown as shutdown_media,
)


class MusicServiceMediaFacade:
    """Preserve download, cache, and shutdown entry points."""

    def download(
        self,
        url: str,
        output_path: str | Path,
        cancel_event: threading.Event | None = None,
        attempt_id: int | None = None,
        on_failure: Callable[[str], None] | None = None,
        title: str | None = None,
        artist: str | None = None,
    ) -> str | None:
        """Compatibility facade for bounded audio downloads."""
        return download_media(
            self,
            url,
            output_path,
            downloader_class=self._audio_downloader_class,
            download_slot_wait_timeout=self._download_slot_wait_timeout,
            download_timeout_seconds=self._download_timeout_seconds,
            cancel_event=cancel_event,
            attempt_id=attempt_id,
            on_failure=on_failure,
            title=title,
            artist=artist,
        )

    def get_cached_telegram_file_id(
        self, provider: str, track_identity: str, quality: str = "best"
    ) -> str | None:
        """Return a cached Telegram audio identifier when the music cache is enabled."""
        cache = getattr(self, "_music_cache", None)
        if cache is None:
            return None
        return cache.get_telegram_file_id(provider, track_identity, quality)

    def cache_telegram_file_id(
        self,
        provider: str,
        track_identity: str,
        file_id: str,
        quality: str = "best",
    ) -> bool:
        """Persist a Telegram file identifier after confirmed delivery."""
        cache = getattr(self, "_music_cache", None)
        return bool(
            cache is not None
            and cache.set_telegram_file_id(provider, track_identity, quality, file_id)
        )

    def invalidate_telegram_file_id(
        self, provider: str, track_identity: str, quality: str = "best"
    ) -> bool:
        """Invalidate a Telegram file identifier rejected by Telegram."""
        cache = getattr(self, "_music_cache", None)
        return bool(
            cache is not None
            and cache.delete_telegram_file_id(provider, track_identity, quality)
        )

    def maintenance_cache(self) -> bool:
        """Run deferred SQLite music-cache maintenance outside request handlers."""
        return maintenance_cache(self)

    def shutdown(self, wait_timeout: float = 5.0) -> bool:
        """Cancel queued work and wait for active provider operations within a deadline."""
        return shutdown_media(self, wait=True, wait_timeout=wait_timeout)

    def shutdown_now(self) -> bool:
        """Cancel queued work without waiting; reserved for emergency process exit."""
        return shutdown_media(self, wait=False, wait_timeout=0.0)
