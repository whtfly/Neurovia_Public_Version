"""Provider-facing compatibility methods for the MusicService facade."""

from __future__ import annotations

import math
import threading
import time
from typing import Any

from music.domain.results.provider_outcome import ProviderOutcome

from music.bootstrap.music_service_execution import (
    coerce_provider_outcome,
    invoke_provider_outcome,
    submit_candidate_provider,
    submit_with_context,
)
from music.bootstrap.music_service_helpers import (
    clean_provider_query_part,
    filter_unwanted_variants,
    normalise_provider_track_identity,
)


class MusicServiceProviderFacade:
    """Preserve legacy provider methods while delegating to focused components."""

    def _search_youtube(
        self,
        query: str,
        max_results: int,
        cancel_event: threading.Event | None = None,
        *,
        deadline=None,
        outcome_recorder=None,
    ) -> list[dict]:
        """Delegate YouTube search to the composed yt-dlp infrastructure adapter."""
        return self._yt_dlp_provider()._search_youtube(
            query,
            max_results,
            cancel_event,
            deadline=deadline,
            outcome_recorder=outcome_recorder,
        )

    def _search_soundcloud(
        self,
        query: str,
        max_results: int,
        cancel_event: threading.Event | None = None,
        *,
        deadline=None,
        outcome_recorder=None,
    ) -> list[dict]:
        """Delegate SoundCloud search to the composed yt-dlp infrastructure adapter."""
        return self._yt_dlp_provider()._search_soundcloud(
            query,
            max_results,
            cancel_event,
            deadline=deadline,
            outcome_recorder=outcome_recorder,
        )

    def _build_ydl_options(self, options: dict) -> dict:
        """Keep the historical MusicService option-builder patch point."""
        return self._yt_dlp_provider()._build_ydl_options(options)

    @staticmethod
    def _acquire_provider_slot(semaphore, cancel_event, timeout: float) -> bool:
        """Acquire a provider slot with bounded waiting and cooperative cancellation."""
        if (
            isinstance(timeout, bool)
            or not isinstance(timeout, (int, float))
            or not math.isfinite(timeout)
            or timeout < 0
        ):
            return False
        deadline = time.monotonic() + float(timeout)
        while True:
            if cancel_event is not None and cancel_event.is_set():
                return False
            remaining = deadline - time.monotonic()
            acquired = (
                semaphore.acquire(blocking=False)
                if remaining <= 0
                else semaphore.acquire(timeout=min(0.1, remaining))
            )
            if acquired:
                if cancel_event is not None and cancel_event.is_set():
                    semaphore.release()
                    return False
                return True
            if remaining <= 0:
                return False


    def _submit_with_context(self, executor, function, *args, **kwargs):
        """Submit work with request context and register its Future lifecycle."""
        return submit_with_context(self, executor, function, *args, **kwargs)

    @staticmethod
    def _coerce_provider_outcome(provider: str, value: Any) -> ProviderOutcome:
        """Accept raw list Futures used by older callers and test doubles."""
        return coerce_provider_outcome(provider, value)

    def _invoke_provider_outcome(
        self,
        provider: str,
        method,
        *args,
        **kwargs,
    ) -> ProviderOutcome:
        """Adapt a legacy list-returning provider method to a typed outcome."""
        return invoke_provider_outcome(self, provider, method, *args, **kwargs)

    def _submit_candidate_provider(self, function, *args, **kwargs):
        """Submit provider work only when an instance-level task slot is available."""
        return submit_candidate_provider(self, function, *args, **kwargs)

    def _extract_candidate_metadata(
        self,
        candidate: dict,
        cancel_event: threading.Event | None = None,
        *,
        deadline: float | None = None,
    ) -> dict | None:
        """Compatibility facade for flat-candidate metadata extraction."""
        return self._yt_dlp_provider()._extract_candidate_metadata(
            candidate,
            cancel_event,
            deadline=deadline,
        )

    def _resolve_flat_candidate_metadata(
        self,
        candidates: list[dict],
        cancel_event: threading.Event | None = None,
        *,
        deadline: float | None = None,
    ) -> list[dict]:
        """Compatibility facade for flat-candidate metadata resolution."""
        return self._yt_dlp_provider()._resolve_flat_candidate_metadata(
            candidates,
            cancel_event,
            extract_candidate_metadata=self._extract_candidate_metadata,
            deadline=deadline,
        )

    @staticmethod
    def _clean_provider_query_part(value: object) -> str:
        """Normalize provider query fragments before network dispatch."""
        return clean_provider_query_part(value)

    @staticmethod
    def _filter_unwanted_variants(results: list[dict], query: str) -> list[dict]:
        """Remove versions that conflict with the requested music variant."""
        return filter_unwanted_variants(results, query)

    @staticmethod
    def _normalise_provider_track_identity(candidate: dict) -> dict:
        """Recover explicit artist/title pairs embedded in provider titles."""
        return normalise_provider_track_identity(candidate)

    def _rank_raw_candidates(
        self,
        raw_candidates: list[dict],
        query: str,
        *,
        expected: dict | None,
        max_results: int,
        cancel_event: threading.Event | None = None,
        variant_query: str | None = None,
    ) -> list[dict]:
        """Compatibility facade for raw candidate enrichment and ranking."""
        kwargs: dict[str, Any] = {
            "expected": expected,
            "max_results": max_results,
            "cancel_event": cancel_event,
        }
        if variant_query is not None:
            kwargs["variant_query"] = variant_query
        return self._candidate_ranking().rank_raw_candidates(
            raw_candidates,
            query,
            **kwargs,
        )
