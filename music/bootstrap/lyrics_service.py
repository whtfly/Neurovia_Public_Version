"""Composition root for Genius and LRCLIB lyrics workflows.

Тексты LRCLIB кэшируются по ID трека в общем кэше музыкального поиска.
"""

import logging
import threading
import time
from email.utils import parsedate_to_datetime
from typing import Any

import requests

import config

from music.application.lyrics_candidate_lookup import LyricsCandidateLookupMixin
from music.application.lyrics_genius_search import LyricsGeniusSearchMixin
from music.application.lyrics_lrclib_search import LyricsLRCLIBSearchMixin
from music.application.lyrics_query_parser import (
    extract_lyric_queries,
    parse_song_query,
)
from music.application.lyrics_record_lookup import LyricsRecordLookupMixin
from music.application.lyrics_verification import (
    LyricsVerificationMixin,
)
from music.domain.models.search_deadline import SearchDeadline
from music.domain.results.provider_outcome import ProviderOutcome, ProviderStatus
from music.infrastructure.providers import genius_lyrics as genius_provider
from music.infrastructure.providers.genius_lyrics import call_genius
from music.infrastructure.cache.single_flight import SingleFlightGroup
from music.infrastructure.providers.genius_record_store import LyricsRecordStoreMixin
from music.infrastructure.providers.lrclib import (
    request_lrclib_outcome,
    search_lrclib_outcome,
)
from services.groq_usage import chat_completion

logger = logging.getLogger("music.lyrics")

# Process-wide concurrency gates: separate LyricsService instances must share
# the same provider limits. Instance aliases below preserve test integrations.
_GENIUS_SEMAPHORE = threading.BoundedSemaphore(3)
_LRCLIB_SEMAPHORE = threading.BoundedSemaphore(1)
_LRCLIB_RATE_LOCK = threading.Lock()
_LRCLIB_NEXT_REQUEST_AT = 0.0
_LRCLIB_RETRY_AT = 0.0


class LyricsService(
    LyricsGeniusSearchMixin,
    LyricsRecordLookupMixin,
    LyricsLRCLIBSearchMixin,
    LyricsCandidateLookupMixin,
    LyricsRecordStoreMixin,
    LyricsVerificationMixin,
):
    """Compose lyrics application workflows with infrastructure adapters."""

    def __init__(self, client=None, cache=None):
        self.client = client
        # Share identical in-flight lookups within this service instance.
        self._single_flight = SingleFlightGroup()
        # SQLiteMusicCache stores complete lyric records by track ID across restarts.
        self.cache = cache
        # Keep instance aliases for existing patch.object/monkeypatch integrations.
        self._genius_semaphore = _GENIUS_SEMAPHORE
        self._lrclib_semaphore = _LRCLIB_SEMAPHORE
        self._lrclib_rate_lock = _LRCLIB_RATE_LOCK

    @property
    def _lrclib_next_request_at(self) -> float:
        return _LRCLIB_NEXT_REQUEST_AT

    @_lrclib_next_request_at.setter
    def _lrclib_next_request_at(self, value: float) -> None:
        global _LRCLIB_NEXT_REQUEST_AT
        _LRCLIB_NEXT_REQUEST_AT = value

    @property
    def _lrclib_retry_at(self) -> float:
        return _LRCLIB_RETRY_AT

    @_lrclib_retry_at.setter
    def _lrclib_retry_at(self, value: float) -> None:
        global _LRCLIB_RETRY_AT
        _LRCLIB_RETRY_AT = value

    @property
    def _genius_token_available(self) -> bool:
        """Expose configured Genius availability to application mixins."""
        return bool(config.GENIUS_TOKEN)

    @property
    def _groq_classifier_model(self) -> str:
        """Expose the configured classifier model to lyrics application flows."""
        return config.GROQ_CLASSIFIER_MODEL

    @property
    def _genius_transient_errors(self) -> tuple[type[BaseException], ...]:
        """Provider transport exceptions that should stop a Genius batch."""
        return (requests.Timeout, requests.ConnectionError, TimeoutError)

    def _create_genius_client(
        self,
        *,
        deadline: SearchDeadline | float | None = None,
        cancel_event: threading.Event | None = None,
    ):
        """Create a short-lived Genius client bounded by the caller's deadline."""
        timeout = 6.0
        if isinstance(deadline, SearchDeadline):
            remaining = deadline.remaining_seconds()
        elif isinstance(deadline, (int, float)) and not isinstance(deadline, bool):
            remaining = float(deadline) - time.monotonic()
        else:
            remaining = None
        if remaining is not None:
            if remaining <= 0:
                raise TimeoutError("Genius deadline expired before client creation")
            timeout = max(0.1, min(timeout, remaining * 0.5))
        return genius_provider.create_genius_client(
            config.GENIUS_TOKEN,
            timeout=timeout,
            deadline=deadline,
            cancel_event=cancel_event,
        )

    @staticmethod
    def _close_genius_session(genius) -> None:
        """Закрывает HTTP-сессию краткоживущего клиента Genius."""
        close = getattr(genius, "close", None)
        if not callable(close):
            session = getattr(genius, "_session", None)
            close = getattr(session, "close", None)
        if callable(close):
            try:
                close()
            except Exception:
                logger.warning("Could not close Genius HTTP session.", exc_info=True)

    @staticmethod
    def _plain_lyrics(record: dict[str, Any]) -> str:
        """Извлекает текст песни из записи LRCLIB."""
        plain = record.get("plainLyrics")
        if isinstance(plain, str) and plain.strip():
            return plain.strip()

        synced = record.get("syncedLyrics")
        if not isinstance(synced, str) or not synced.strip():
            return ""

        lines = []
        for line in synced.splitlines():
            cleaned = line.strip()
            if cleaned.startswith("[") and "]" in cleaned:
                cleaned = cleaned.split("]", 1)[1].strip()
            if cleaned:
                lines.append(cleaned)
        return "\n".join(lines)

    def _chat_completion(self, *args, **kwargs):
        """Resolve the module-level completion adapter at call time for compatibility."""
        return chat_completion(*args, **kwargs)

    def _parse_song_query(
        self,
        query: str,
        *,
        cancel_event: threading.Event | None = None,
        deadline: SearchDeadline | None = None,
    ) -> dict[str, str | None]:
        """Разделяет название, исполнителя и фрагмент текста, указанные пользователем."""
        return parse_song_query(
            self.client,
            query,
            cancel_event=cancel_event,
            deadline=deadline,
            classifier_model=config.GROQ_CLASSIFIER_MODEL,
            completion=chat_completion,
            logger=logger,
        )

    def _search_lrclib_provider_outcome(
        self,
        params: dict[str, str],
        *,
        request,
        cancel_event: threading.Event | None,
        deadline: SearchDeadline | None,
    ) -> ProviderOutcome:
        """Compose the LRCLIB provider adapter for the application search flow."""
        return search_lrclib_outcome(
            params,
            request=request,
            cancel_event=cancel_event,
            deadline=deadline,
            logger=logger,
        )

    def _lrclib_request_outcome(
        self,
        url: str,
        *,
        params: dict[str, str] | None = None,
        cancel_event: threading.Event | None = None,
        deadline: SearchDeadline | None = None,
    ) -> ProviderOutcome:
        """Выполняет LRCLIB HTTP-запрос, сохраняя тип причины отказа."""
        return request_lrclib_outcome(
            url,
            params=params,
            cancel_event=cancel_event,
            deadline=deadline,
            semaphore=self._lrclib_semaphore,
            rate_lock=self._lrclib_rate_lock,
            get_next_request_at=lambda: self._lrclib_next_request_at,
            set_next_request_at=lambda value: setattr(
                self, "_lrclib_next_request_at", value
            ),
            get_retry_at=lambda: self._lrclib_retry_at,
            set_retry_at=lambda value: setattr(self, "_lrclib_retry_at", value),
            http_get=requests.get,
            request_exception=requests.RequestException,
            parse_http_date=parsedate_to_datetime,
            monotonic=time.monotonic,
            sleep=time.sleep,
            wall_time=time.time,
            logger=logger,
        )

    def _lrclib_request(
        self,
        url: str,
        *,
        params: dict[str, str] | None = None,
        cancel_event: threading.Event | None = None,
        deadline: SearchDeadline | None = None,
    ):
        """Совместимый response-or-None контракт для получения трека по ID."""
        outcome = self._lrclib_request_outcome(
            url,
            params=params,
            cancel_event=cancel_event,
            deadline=deadline,
        )
        return outcome.items[0] if outcome.status is ProviderStatus.OK else None

    def _call_genius(
        self,
        method,
        *args,
        cancel_event: threading.Event | None = None,
        deadline: float | None = None,
        outcome_recorder=None,
        **kwargs,
    ):
        return call_genius(
            method,
            *args,
            semaphore=self._genius_semaphore,
            outcome_recorder=outcome_recorder,
            request_exception=requests.RequestException,
            monotonic=time.monotonic,
            cancel_event=cancel_event,
            deadline=deadline,
            **kwargs,
        )

    def _extract_lyric_queries(
        self,
        raw_query: str,
        *,
        deadline: SearchDeadline | None = None,
    ) -> list[str]:
        """Delegate lyric-clue extraction to the application query planner."""
        return extract_lyric_queries(
            raw_query,
            client=self.client,
            deadline=deadline,
            classifier_model=config.GROQ_CLASSIFIER_MODEL,
            completion=chat_completion,
            logger=logger,
        )
