"""Genius search orchestration and typed outcome mapping."""

import inspect
import logging
import threading
from copy import deepcopy

from music.domain.models.search_deadline import SearchDeadline
from music.domain.text_normalization import normalize_text
from music.domain.errors import (
    SingleFlightCancelled,
    SingleFlightTimeout,
)
from music.domain.results.provider_outcome import ProviderStatus as DomainProviderStatus
from music.application.lyrics_genius_candidate_search import LyricsGeniusCandidateSearchMixin
from music.domain.results.provider_outcome import ProviderOutcome, ProviderStatus
from music.application.lyrics_genius_search_pipeline import (
    LYRIC_SEARCH_CLUE_LIMIT,  # noqa: F401 - compatibility re-export
    LYRICS_SEARCH_TIMEOUT_SECONDS,  # noqa: F401 - compatibility re-export
    LyricsGeniusSearchPipelineMixin,
)

logger = logging.getLogger("music.lyrics")


class LyricsGeniusSearchMixin(
    LyricsGeniusCandidateSearchMixin,
    LyricsGeniusSearchPipelineMixin,
):
    """Compose Genius search strategies with outcome mapping."""

    def search_outcome(
        self,
        query: str,
        context: str | None = None,
        cancel_event: threading.Event | None = None,
        force_lyric_search: bool = False,
        force_title_search: bool = False,
        deadline: SearchDeadline | None = None,
    ) -> ProviderOutcome:
        """Coalesce Genius searches and use pipeline-positive/short negative caching."""
        if cancel_event is not None and cancel_event.is_set():
            return ProviderOutcome(
                provider="Genius",
                status=ProviderStatus.CANCELLED,
            )
        operation_deadline = deadline or SearchDeadline.after(
            LYRICS_SEARCH_TIMEOUT_SECONDS
        )
        if operation_deadline.expired():
            return ProviderOutcome(
                provider="Genius",
                status=ProviderStatus.TIMEOUT,
                error_type="DeadlineBeforeSearch",
                retryable=True,
            )

        cache_key = self._result_cache_key(query, context)
        if force_lyric_search:
            cache_key += "\\0lyric-fragment"
        if force_title_search:
            cache_key += "\\0title-search"

        cache = getattr(self, "cache", None)
        if cache is not None:
            try:
                cached = cache.get_search_outcome("lyrics_search:v2", cache_key, 10)
            except Exception:
                cached = None
                logger.warning("Genius search cache read failed.", exc_info=True)
            if cached is not None and cached.status is DomainProviderStatus.EMPTY:
                return ProviderOutcome(
                    provider="Genius",
                    status=ProviderStatus.EMPTY,
                )

        def execute(operation_cancel_event):
            search_method = self._search_outcome_uncached
            search_kwargs = {
                "context": context,
                "cancel_event": operation_cancel_event,
                "force_lyric_search": force_lyric_search,
                "deadline": operation_deadline,
            }
            try:
                search_parameters = inspect.signature(search_method).parameters
            except (TypeError, ValueError):
                search_parameters = {}
            accepts_extra_keywords = any(
                parameter.kind is inspect.Parameter.VAR_KEYWORD
                for parameter in search_parameters.values()
            )
            if "force_title_search" in search_parameters or accepts_extra_keywords:
                search_kwargs["force_title_search"] = force_title_search
            return search_method(query, **search_kwargs)

        try:
            if cancel_event is not None:
                # Cancellation belongs to this caller; never detach it from
                # synchronous Genius work behind a shared leader.
                outcome = execute(cancel_event)
            else:
                outcome = self._single_flight.do(
                    ("genius", normalize_text(query), cache_key),
                    lambda: execute(None),
                    deadline=operation_deadline,
                )
        except SingleFlightCancelled:
            return ProviderOutcome(
                provider="Genius",
                status=ProviderStatus.CANCELLED,
            )
        except SingleFlightTimeout:
            return ProviderOutcome(
                provider="Genius",
                status=ProviderStatus.TIMEOUT,
                error_type="SingleFlightDeadlineExceeded",
                retryable=True,
            )

        if cache is not None:
            try:
                if outcome.status is ProviderStatus.EMPTY:
                    cache.set_negative_search(
                        "lyrics_search:v2",
                        cache_key,
                        status=DomainProviderStatus.EMPTY,
                        ttl_seconds=240,
                    )
            except Exception:
                logger.warning("Genius search cache write failed.", exc_info=True)
        return deepcopy(outcome)

    def _search_outcome_uncached(
        self,
        query: str,
        context: str | None = None,
        cancel_event: threading.Event | None = None,
        force_lyric_search: bool = False,
        force_title_search: bool = False,
        deadline: SearchDeadline | None = None,
    ) -> ProviderOutcome:
        """Execute one uncached Genius search and preserve its provider outcome."""
        recorded = None

        def record(status, *, error_type=None, retryable=False):
            nonlocal recorded
            recorded = (status, error_type, retryable)

        try:
            result = self.search(
                query,
                context=context,
                cancel_event=cancel_event,
                force_lyric_search=force_lyric_search,
                force_title_search=force_title_search,
                deadline=deadline,
                outcome_recorder=record,
            )
        except Exception as exc:
            logger.exception("[MUSIC][PROVIDER][SYSTEM_ERROR] provider=Genius")
            return ProviderOutcome(
                provider="Genius",
                status=ProviderStatus.ERROR,
                error_type=type(exc).__name__,
            )
        if cancel_event is not None and cancel_event.is_set():
            status, error_type, retryable = ProviderStatus.CANCELLED, None, False
        elif isinstance(result, dict):
            if recorded is not None:
                recorded_status, error_type, retryable = recorded
                status = (
                    ProviderStatus.PARTIAL
                    if recorded_status
                    in {ProviderStatus.TIMEOUT, ProviderStatus.RATE_LIMITED, ProviderStatus.ERROR}
                    else recorded_status
                )
            else:
                status, error_type, retryable = ProviderStatus.OK, None, False
        elif recorded is not None:
            status, error_type, retryable = recorded
        elif not self._genius_token_available:
            status, error_type, retryable = (
                ProviderStatus.ERROR,
                "MissingGeniusToken",
                False,
            )
        else:
            status, error_type, retryable = ProviderStatus.EMPTY, None, False
        return ProviderOutcome(
            provider="Genius",
            status=status,
            items=tuple(result.get("candidates", ()))
            if isinstance(result, dict)
            else (),
            error_type=error_type,
            retryable=retryable,
        )
