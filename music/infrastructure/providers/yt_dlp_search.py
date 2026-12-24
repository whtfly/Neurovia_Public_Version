"""YouTube and SoundCloud yt-dlp search operations."""

import logging
import re
import threading
from typing import Any, cast

from music.domain.models.search_deadline import SearchDeadline

import yt_dlp
import config

from music.infrastructure.provider_runtime import (
    PROVIDER_SLOT_WAIT_TIMEOUT,
    _YtDlpLogger,
    abandon_provider_probe,
    provider_is_available,
    record_provider_failure,
    record_provider_success,
)

logger = logging.getLogger("music.provider")


def _soundcloud_ytdlp_cache_dir() -> str:
    """Return the app-local yt-dlp cache used to retain SoundCloud client IDs."""
    return str(config.DATA_DIR.parent / "cache" / "yt-dlp")


class YtDlpSearchMixin:
    """Implement bounded YouTube and SoundCloud discovery operations."""

    def _search_youtube(
        self,
        query: str,
        max_results: int,
        cancel_event: threading.Event | None = None,
        *,
        deadline: SearchDeadline | None = None,
        outcome_recorder=None,
    ) -> list[dict]:
        outcome_recorded = False

        def record_outcome(status, *, error_type=None, retryable=False):
            nonlocal outcome_recorded
            outcome_recorded = True
            if outcome_recorder is not None:
                outcome_recorder(
                    status,
                    error_type=error_type,
                    retryable=retryable,
                )

        logger.debug("[MUSIC][SOURCE][YOUTUBE][START] query_len=%s", len(query))
        if cancel_event is not None and cancel_event.is_set():
            record_outcome(self.provider_status.CANCELLED)
            return []
        if deadline is not None and deadline.expired():
            record_outcome(
                self.provider_status.TIMEOUT,
                error_type="ProviderTimeout",
                retryable=True,
            )
            return []
        if not provider_is_available("YouTube", operation="search"):
            record_outcome(
                self.provider_status.RATE_LIMITED,
                error_type="CircuitBreakerOpen",
                retryable=True,
            )
            logger.info("[MUSIC][SOURCE][YOUTUBE][COOLDOWN]")
            return []
        try:
            provider_slot_acquired = self.dependencies.acquire_provider_slot(
                self.dependencies.youtube_search_semaphore,
                cancel_event,
                min(
                    PROVIDER_SLOT_WAIT_TIMEOUT,
                    max(0.0, deadline.remaining_seconds()),
                )
                if deadline is not None
                else PROVIDER_SLOT_WAIT_TIMEOUT,
            )
        except Exception:
            abandon_provider_probe("YouTube", operation="search")
            raise
        if not provider_slot_acquired:
            if cancel_event is not None and cancel_event.is_set():
                record_outcome(
                    self.provider_status.CANCELLED
                )
            else:
                record_outcome(
                    self.provider_status.TIMEOUT,
                    error_type="CapacityTimeout",
                    retryable=True,
                )
                logger.warning("[MUSIC][SOURCE][YOUTUBE][CAPACITY_TIMEOUT]")
            abandon_provider_probe("YouTube", operation="search")
            return []

        try:
            rate_slot_acquired = self.dependencies.youtube_rate_limiter.acquire(
                cancel_event=cancel_event,
                timeout=(
                    min(
                        PROVIDER_SLOT_WAIT_TIMEOUT,
                        max(0.0, deadline.remaining_seconds()),
                    )
                    if deadline is not None
                    else PROVIDER_SLOT_WAIT_TIMEOUT
                ),
            )
        except Exception:
            self.dependencies.youtube_search_semaphore.release()
            abandon_provider_probe("YouTube", operation="search")
            raise
        if not rate_slot_acquired:
            self.dependencies.youtube_search_semaphore.release()
            abandon_provider_probe("YouTube", operation="search")
            if cancel_event is not None and cancel_event.is_set():
                record_outcome(
                    self.provider_status.CANCELLED
                )
            else:
                record_outcome(
                    self.provider_status.TIMEOUT,
                    error_type="RateLimitWaitTimeout",
                    retryable=True,
                )
                logger.warning("[MUSIC][SOURCE][YOUTUBE][RATE_LIMIT_WAIT_TIMEOUT]")
            return []

        remaining_budget = (
            deadline.remaining_seconds() if deadline is not None else None
        )
        if remaining_budget is not None and remaining_budget <= 0:
            self.dependencies.youtube_search_semaphore.release()
            abandon_provider_probe("YouTube", operation="search")
            if cancel_event is not None and cancel_event.is_set():
                record_outcome(
                    self.provider_status.CANCELLED
                )
            else:
                record_outcome(
                    self.provider_status.TIMEOUT,
                    error_type="ProviderTimeout",
                    retryable=True,
                )
            return []
        socket_timeout = (
            min(6.0, remaining_budget) if remaining_budget is not None else 6
        )
        options: dict[str, Any] = {
            "format": "bestaudio/best",
            "noplaylist": True,
            "quiet": True,
            "default_search": f"ytsearch{max_results * 2}:",
            # Search metadata only; resolve the selected video during download.
            # Expanding every result here makes exact-track searches needlessly slow.
            "extract_flat": "in_playlist",
            "cachedir": False,
            "socket_timeout": socket_timeout,
            "retries": 0,
            "extractor_retries": 0,
            # Skip unavailable/age-restricted entries without aborting the
            # entire YouTube search playlist.
            "ignoreerrors": True,
            "logger": _YtDlpLogger(),
        }

        results = []
        provider_error = False

        try:
            if cancel_event is not None and cancel_event.is_set():
                record_outcome(
                    self.provider_status.CANCELLED
                )
                return []
            options["_neurovia_youtube_egress"] = True
            self.dependencies.build_ydl_options(options)
            with yt_dlp.YoutubeDL(cast(Any, options)) as ydl:
                info = ydl.extract_info(
                    f"ytsearch{max_results * 2}:{query}", download=False
                )

            if deadline is not None and deadline.expired():
                provider_error = True
                record_provider_failure(
                    "YouTube",
                    operation="search",
                    cooldown_seconds=45.0,
                )
                record_outcome(
                    self.provider_status.TIMEOUT,
                    error_type="ProviderTimeout",
                    retryable=True,
                )
                return []

            if info and "entries" in info:
                for entry in info["entries"]:
                    if cancel_event is not None and cancel_event.is_set():
                        break
                    if deadline is not None and deadline.expired():
                        break
                    if not entry:
                        continue

                    duration = entry.get("duration")

                    url = next(
                        (
                            str(candidate_url)
                            for candidate_url in (
                                entry.get("webpage_url"),
                                entry.get("url"),
                            )
                            if candidate_url
                            and self.dependencies.is_allowed_music_url(
                                str(candidate_url)
                            )
                        ),
                        None,
                    )
                    if not url:
                        video_id = str(entry.get("id") or "")
                        if re.fullmatch(r"[A-Za-z0-9_-]{6,20}", video_id):
                            canonical_url = (
                                f"https://www.youtube.com/watch?v={video_id}"
                            )
                            if self.dependencies.is_allowed_music_url(canonical_url):
                                url = canonical_url

                    if not url:
                        continue

                    results.append(
                        self.raw_track_candidate.from_provider_entry(
                            entry,
                            source="YouTube",
                            url=url,
                            duration=duration,
                        ).to_dict()
                    )

        except yt_dlp.utils.DownloadError as exc:
            provider_error = True
            message = str(exc)
            normalized_message = message.casefold()
            rate_limited = (
                "429" in normalized_message
                or "too many requests" in normalized_message
                or "rate limit" in normalized_message
            )
            provider_timeout = _YtDlpLogger._is_transient_network_error(
                message
            ) and any(
                marker in normalized_message
                for marker in ("timeout", "timed out", "timed-out")
            )
            bot_check = any(
                marker in normalized_message
                for marker in (
                    "sign in to confirm you're not a bot",
                    "sign in to confirm you are not a bot",
                    "confirm you're not a bot",
                    "confirm you are not a bot",
                    "not a bot",
                )
            )
            server_error = _YtDlpLogger._is_server_error(message)
            age_restricted = _YtDlpLogger._is_age_restriction(message)
            if rate_limited or provider_timeout or bot_check or server_error:
                record_provider_failure(
                    "YouTube",
                    operation="search",
                    cooldown_seconds=120.0
                    if bot_check
                    else 90.0
                    if rate_limited
                    else 45.0
                    if provider_timeout
                    else 60.0,
                )
            record_outcome(
                self.provider_status.RATE_LIMITED
                if rate_limited
                else self.provider_status.TIMEOUT
                if provider_timeout
                else self.provider_status.ERROR,
                error_type=(
                    "RateLimited"
                    if rate_limited
                    else "ProviderTimeout"
                    if provider_timeout
                    else type(exc).__name__
                ),
                retryable=rate_limited
                or _YtDlpLogger._is_transient_network_error(message),
            )
            if age_restricted:
                # A per-video age gate must not poison a provider-wide circuit.
                record_provider_success("YouTube", operation="search")
                logger.warning(
                    "YouTube пропустил результаты с возрастным ограничением. "
                    "Продолжаем поиск по другим источникам."
                )
            else:
                logger.warning(
                    "YouTube не смог выполнить поиск: %s",
                    _YtDlpLogger._sanitize(message),
                )
        except Exception as exc:
            provider_error = True
            record_outcome(
                self.provider_status.ERROR,
                error_type=type(exc).__name__,
            )
            logger.exception("[MUSIC][SOURCE][YOUTUBE][ERROR] query_len=%s", len(query))
        finally:
            self.dependencies.youtube_search_semaphore.release()
            if provider_error or (cancel_event is not None and cancel_event.is_set()):
                abandon_provider_probe("YouTube", operation="search")

        if deadline is not None and deadline.expired() and not provider_error:
            provider_error = True
            record_provider_failure(
                "YouTube",
                operation="search",
                cooldown_seconds=45.0,
            )
            record_outcome(
                self.provider_status.TIMEOUT,
                error_type="ProviderTimeout",
                retryable=True,
            )
        if not provider_error and not (
            cancel_event is not None and cancel_event.is_set()
        ):
            record_provider_success("YouTube", operation="search")
        if not outcome_recorded:
            if cancel_event is not None and cancel_event.is_set():
                record_outcome(
                    self.provider_status.CANCELLED
                )
            else:
                record_outcome(
                    self.provider_status.OK
                    if results
                    else self.provider_status.EMPTY,
                )
        logger.debug(
            "[MUSIC][SOURCE][YOUTUBE][%s] query_len=%s results=%s",
            "SUCCESS" if results else ("ERROR" if provider_error else "NO_RESULTS"),
            len(query),
            len(results),
        )
        return results

    def _search_soundcloud(
        self,
        query: str,
        max_results: int,
        cancel_event: threading.Event | None = None,
        *,
        deadline: SearchDeadline | None = None,
        outcome_recorder=None,
    ) -> list[dict]:
        outcome_recorded = False

        def record_outcome(status, *, error_type=None, retryable=False):
            nonlocal outcome_recorded
            outcome_recorded = True
            if outcome_recorder is not None:
                outcome_recorder(
                    status,
                    error_type=error_type,
                    retryable=retryable,
                )

        logger.debug("[MUSIC][SOURCE][SOUNDCLOUD][START] query_len=%s", len(query))
        if cancel_event is not None and cancel_event.is_set():
            record_outcome(self.provider_status.CANCELLED)
            return []
        if deadline is not None and deadline.expired():
            record_outcome(
                self.provider_status.TIMEOUT,
                error_type="ProviderTimeout",
                retryable=True,
            )
            return []
        if not provider_is_available("SoundCloud", operation="search"):
            record_outcome(
                self.provider_status.RATE_LIMITED,
                error_type="ProviderCooldown",
                retryable=False,
            )
            logger.info("[MUSIC][SOURCE][SOUNDCLOUD][COOLDOWN]")
            return []
        try:
            provider_slot_acquired = self.dependencies.acquire_provider_slot(
                self.dependencies.soundcloud_search_semaphore,
                cancel_event,
                min(
                    PROVIDER_SLOT_WAIT_TIMEOUT,
                    max(0.0, deadline.remaining_seconds()),
                )
                if deadline is not None
                else PROVIDER_SLOT_WAIT_TIMEOUT,
            )
        except Exception:
            abandon_provider_probe("SoundCloud", operation="search")
            raise
        if not provider_slot_acquired:
            if cancel_event is not None and cancel_event.is_set():
                record_outcome(
                    self.provider_status.CANCELLED
                )
            else:
                record_outcome(
                    self.provider_status.TIMEOUT,
                    error_type="CapacityTimeout",
                    retryable=True,
                )
                logger.warning("[MUSIC][SOURCE][SOUNDCLOUD][CAPACITY_TIMEOUT]")
            abandon_provider_probe("SoundCloud", operation="search")
            return []

        try:
            rate_slot_acquired = self.dependencies.soundcloud_rate_limiter.acquire(
                cancel_event=cancel_event,
                timeout=(
                    min(
                        PROVIDER_SLOT_WAIT_TIMEOUT,
                        max(0.0, deadline.remaining_seconds()),
                    )
                    if deadline is not None
                    else PROVIDER_SLOT_WAIT_TIMEOUT
                ),
            )
        except Exception:
            self.dependencies.soundcloud_search_semaphore.release()
            abandon_provider_probe("SoundCloud", operation="search")
            raise
        if not rate_slot_acquired:
            self.dependencies.soundcloud_search_semaphore.release()
            abandon_provider_probe("SoundCloud", operation="search")
            if cancel_event is not None and cancel_event.is_set():
                record_outcome(
                    self.provider_status.CANCELLED
                )
            else:
                record_outcome(
                    self.provider_status.TIMEOUT,
                    error_type="RateLimitWaitTimeout",
                    retryable=True,
                )
                logger.warning("[MUSIC][SOURCE][SOUNDCLOUD][RATE_LIMIT_WAIT_TIMEOUT]")
            return []

        remaining_budget = (
            deadline.remaining_seconds() if deadline is not None else None
        )
        if remaining_budget is not None and remaining_budget <= 0:
            self.dependencies.soundcloud_search_semaphore.release()
            abandon_provider_probe("SoundCloud", operation="search")
            if cancel_event is not None and cancel_event.is_set():
                record_outcome(
                    self.provider_status.CANCELLED
                )
            else:
                record_outcome(
                    self.provider_status.TIMEOUT,
                    error_type="ProviderTimeout",
                    retryable=True,
                )
            return []
        socket_timeout = (
            min(6.0, remaining_budget) if remaining_budget is not None else 6
        )
        options: dict[str, Any] = {
            "format": "bestaudio/best",
            "noplaylist": True,
            "quiet": True,
            "default_search": f"scsearch{max_results * 2}:",
            "extract_flat": "in_playlist",
            # SoundCloud's public client ID is cached by yt-dlp. Keep this
            # cache enabled so a transient homepage/WAF failure does not
            # break every subsequent search.
            "cachedir": _soundcloud_ytdlp_cache_dir(),
            "socket_timeout": socket_timeout,
            "retries": 0,
            "extractor_retries": 0,
            "logger": _YtDlpLogger(),
        }

        results = []
        provider_error = False

        try:
            if cancel_event is not None and cancel_event.is_set():
                record_outcome(
                    self.provider_status.CANCELLED
                )
                return []
            self.dependencies.build_ydl_options(options)
            with yt_dlp.YoutubeDL(cast(Any, options)) as ydl:
                info = ydl.extract_info(
                    f"scsearch{max_results * 2}:{query}", download=False
                )

            if deadline is not None and deadline.expired():
                provider_error = True
                record_provider_failure(
                    "SoundCloud",
                    operation="search",
                    cooldown_seconds=45.0,
                )
                record_outcome(
                    self.provider_status.TIMEOUT,
                    error_type="ProviderTimeout",
                    retryable=True,
                )
                return []

            if info and "entries" in info:
                for entry in info["entries"]:
                    if cancel_event is not None and cancel_event.is_set():
                        break
                    if deadline is not None and deadline.expired():
                        break
                    if not entry:
                        continue

                    duration = entry.get("duration")

                    url = next(
                        (
                            str(candidate_url)
                            for candidate_url in (
                                entry.get("webpage_url"),
                                entry.get("url"),
                            )
                            if candidate_url
                            and self.dependencies.is_allowed_music_url(
                                str(candidate_url)
                            )
                        ),
                        None,
                    )
                    if not url:
                        continue

                    results.append(
                        self.raw_track_candidate.from_provider_entry(
                            entry,
                            source="SoundCloud",
                            url=url,
                            duration=duration,
                        ).to_dict()
                    )

        except yt_dlp.utils.DownloadError as exc:
            provider_error = True
            message = str(exc)
            normalized_message = message.casefold()
            rate_limited = (
                "429" in normalized_message
                or "too many requests" in normalized_message
                or "rate limit" in normalized_message
            )
            provider_timeout = _YtDlpLogger._is_transient_network_error(
                message
            ) and any(
                marker in normalized_message
                for marker in ("timeout", "timed out", "timed-out")
            )
            server_error = _YtDlpLogger._is_server_error(message)
            if rate_limited or provider_timeout or server_error:
                record_provider_failure(
                    "SoundCloud",
                    operation="search",
                    cooldown_seconds=90.0 if rate_limited else 45.0,
                )
            record_outcome(
                self.provider_status.TIMEOUT,
                error_type=(
                    "RateLimited"
                    if rate_limited
                    else "ProviderTimeout"
                    if provider_timeout
                    else type(exc).__name__
                ),
                retryable=rate_limited
                or _YtDlpLogger._is_transient_network_error(message),
            )
            first_line = _YtDlpLogger._sanitize(message)
            if _YtDlpLogger._is_transient_network_error(message):
                logger.warning(
                    "[MUSIC][SOURCE][SOUNDCLOUD][NETWORK_ERROR] query_len=%s error=%s",
                    len(query),
                    first_line,
                )
            else:
                logger.warning(
                    "[MUSIC][SOURCE][SOUNDCLOUD][ERROR] query_len=%s error=%s",
                    len(query),
                    first_line,
                )
        except Exception as exc:
            provider_error = True
            record_outcome(
                self.provider_status.ERROR,
                error_type=type(exc).__name__,
            )
            logger.exception(
                "[MUSIC][SOURCE][SOUNDCLOUD][ERROR] query_len=%s", len(query)
            )
        finally:
            self.dependencies.soundcloud_search_semaphore.release()
            if provider_error or (cancel_event is not None and cancel_event.is_set()):
                abandon_provider_probe("SoundCloud", operation="search")

        if deadline is not None and deadline.expired() and not provider_error:
            provider_error = True
            record_provider_failure(
                "SoundCloud",
                operation="search",
                cooldown_seconds=45.0,
            )
            record_outcome(
                self.provider_status.TIMEOUT,
                error_type="ProviderTimeout",
                retryable=True,
            )
        if not provider_error and not (
            cancel_event is not None and cancel_event.is_set()
        ):
            record_provider_success("SoundCloud", operation="search")
        if not outcome_recorded:
            if cancel_event is not None and cancel_event.is_set():
                record_outcome(
                    self.provider_status.CANCELLED
                )
            else:
                record_outcome(
                    self.provider_status.OK
                    if results
                    else self.provider_status.EMPTY,
                )
        logger.debug(
            "[MUSIC][SOURCE][SOUNDCLOUD][%s] query_len=%s results=%s",
            "SUCCESS" if results else ("ERROR" if provider_error else "NO_RESULTS"),
            len(query),
            len(results),
        )
        return results
