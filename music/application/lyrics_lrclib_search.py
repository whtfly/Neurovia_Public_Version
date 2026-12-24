"""LRCLIB search orchestration and typed-result caching."""

from __future__ import annotations

import logging
import threading
from copy import deepcopy
from typing import Any

from music.domain.errors import SingleFlightCancelled, SingleFlightTimeout
from music.domain.models.search_deadline import SearchDeadline
from music.domain.results.provider_outcome import (
    ProviderOutcome,
    ProviderStatus,
)
from music.domain.text_normalization import normalize_text

logger = logging.getLogger("music.lyrics")


class LyricsLRCLIBSearchMixin:
    """Own cached, coalesced LRCLIB searches above the HTTP transport."""

    def _lrclib_search_outcome(
        self,
        params: dict[str, str],
        *,
        cancel_event: threading.Event | None = None,
        deadline: SearchDeadline | None = None,
    ) -> ProviderOutcome:
        """Ищет в LRCLIB и возвращает полный типизированный результат."""
        if cancel_event is not None and cancel_event.is_set():
            return ProviderOutcome("LRCLIB", ProviderStatus.CANCELLED)
        if deadline is not None and deadline.expired():
            return ProviderOutcome(
                "LRCLIB",
                ProviderStatus.TIMEOUT,
                error_type="DeadlineBeforeSearch",
                retryable=True,
            )

        def request(url, *, params, cancel_event=None, deadline=None):
            """Call the typed transport directly; no thread-local result channel."""
            return self._lrclib_request_outcome(
                url,
                params=params,
                cancel_event=cancel_event,
                deadline=deadline,
            )

        cache_query = "&".join(
            f"{normalize_text(str(key))}={normalize_text(str(value))}"
            for key, value in sorted(params.items())
        )
        cache = self.cache
        if cache is not None:
            try:
                cached = cache.get_search_outcome("lrclib_search:v1", cache_query, 10)
            except Exception:
                cached = None
                logger.warning("LRCLIB search cache read failed.", exc_info=True)
            if cached is not None:
                if cached.status is ProviderStatus.EMPTY:
                    return ProviderOutcome("LRCLIB", ProviderStatus.EMPTY)
                if cached.status is ProviderStatus.OK:
                    return ProviderOutcome.from_items("LRCLIB", list(cached.items))

        operation_deadline = deadline or SearchDeadline.after(15.0)

        def execute(operation_cancel_event):
            return self._search_lrclib_provider_outcome(
                params,
                request=request,
                cancel_event=operation_cancel_event,
                deadline=operation_deadline,
            )

        try:
            if cancel_event is not None:
                # The caller owns this cancellation signal; do not detach it
                # from the provider request behind a shared leader.
                outcome = execute(cancel_event)
            else:
                outcome = self._single_flight.do(
                    ("lrclib-search", cache_query),
                    lambda: execute(None),
                    deadline=operation_deadline,
                )
        except SingleFlightCancelled:
            return ProviderOutcome("LRCLIB", ProviderStatus.CANCELLED)
        except SingleFlightTimeout:
            return ProviderOutcome(
                "LRCLIB",
                ProviderStatus.TIMEOUT,
                error_type="SingleFlightDeadlineExceeded",
                retryable=True,
            )

        if cache is not None:
            try:
                if outcome.status is ProviderStatus.OK and outcome.items:
                    cache.set_search(
                        "lrclib_search:v1",
                        cache_query,
                        10,
                        [
                            dict(item)
                            for item in outcome.items
                            if isinstance(item, dict)
                        ],
                        ttl_seconds=15 * 60,
                    )
                elif outcome.status is ProviderStatus.EMPTY:
                    cache.set_negative_search(
                        "lrclib_search:v1",
                        cache_query,
                        status=ProviderStatus.EMPTY,
                        ttl_seconds=240,
                    )
            except Exception:
                logger.warning("LRCLIB search cache write failed.", exc_info=True)
        return deepcopy(outcome)

    def _lrclib_search(
        self,
        params: dict[str, str],
        *,
        cancel_event: threading.Event | None = None,
        deadline: SearchDeadline | None = None,
    ) -> list[dict[str, Any]]:
        """Compatibility list contract over the typed LRCLIB outcome."""
        outcome = self._lrclib_search_outcome(
            params,
            cancel_event=cancel_event,
            deadline=deadline,
        )
        if outcome.status in {
            ProviderStatus.OK,
            ProviderStatus.PARTIAL,
            ProviderStatus.EMPTY,
        }:
            return list(outcome.items)
        return []
