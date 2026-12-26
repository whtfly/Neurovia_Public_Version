"""Search-facing compatibility methods for the MusicService facade."""

from __future__ import annotations

import inspect
import threading
from copy import deepcopy
from typing import Callable

from music.application.candidate_ranking import CandidateRanking
from music.application.candidate_search import CandidateSearch
from music.application.music_search import MusicSearch
from music.domain.errors import SingleFlightCancelled, SingleFlightTimeout
from music.domain.results.search_result import SearchResult
from music.domain.text_normalization import normalize_match_text
from music.infrastructure.providers.yt_dlp_audio import YtDlpAudioProvider
from music.bootstrap.music_service_helpers import canonical_music_fallback_url


class MusicServiceSearchFacade:
    """Preserve legacy search methods and compose modular application services."""

    def _candidate_ranking(self) -> CandidateRanking:
        """Build ranking with explicit identity and enrichment dependencies."""
        return self._candidate_ranking_component

    def _music_search(self) -> MusicSearch:
        """Build primary search orchestration with explicit runtime dependencies."""
        return self._music_search_component

    def _candidate_search(self) -> CandidateSearch:
        """Build candidate orchestration with separated provider-search capabilities."""
        return self._candidate_search_component

    def _yt_dlp_provider(self) -> YtDlpAudioProvider:
        """Build the yt-dlp adapter with explicit infrastructure dependencies."""
        return self._yt_dlp_provider_component

    def resolve_direct_track_url(
        self,
        url: str,
        source: str,
        cancel_event: threading.Event | None = None,
        *,
        deadline: float | None = None,
    ) -> dict | None:
        """Resolve a direct provider URL through the application search use case."""
        return self._music_search().resolve_direct_track_url(
            url,
            source,
            cancel_event,
            deadline=deadline,
        )

    def search_with_discovery_result(
        self,
        query: str,
        max_results: int = 5,
        cancel_event: threading.Event | None = None,
        lyric_query: bool = False,
        progress_callback: Callable[[], None] | None = None,
    ) -> SearchResult[dict]:
        """Return direct fallback candidates with provider degradation metadata."""
        if (
            not isinstance(max_results, int)
            or isinstance(max_results, bool)
            or max_results < 1
        ):
            raise ValueError("max_results must be positive")
        expected = {} if lyric_query else None

        def execute(limit: int, event):
            search_impl = self._music_search()
            search_kwargs = {
                "max_results": limit,
                "cancel_event": event,
                "expected": expected,
                "cache_max_results": max_results,
                "allow_unverified": lyric_query,
                "return_outcome": True,
                "progress_callback": progress_callback,
            }
            try:
                parameters = inspect.signature(search_impl.search).parameters
            except (TypeError, ValueError):
                parameters = {}
            lyric_query_parameter = parameters.get("lyric_query")
            accepts_lyric_keyword = (
                lyric_query_parameter is not None
                and lyric_query_parameter.kind
                is not inspect.Parameter.POSITIONAL_ONLY
            ) or any(
                parameter.kind is inspect.Parameter.VAR_KEYWORD
                for parameter in parameters.values()
            )
            if accepts_lyric_keyword:
                search_kwargs["lyric_query"] = lyric_query
            return search_impl.search(query, **search_kwargs)

        result = execute(max_results, cancel_event)
        if isinstance(result, SearchResult):
            items = deepcopy(list(result.items[:max_results]))
            outcome = result.outcome
            metadata = result.metadata
        else:
            items = deepcopy(list(result or ())[:max_results])
            outcome = None
            metadata = {}
        return SearchResult(
            primary=tuple(items),
            outcome=outcome,
            metadata=metadata,
        )

    def search_with_discovery(
        self,
        query: str,
        max_results: int = 5,
        cancel_event: threading.Event | None = None,
        lyric_query: bool = False,
        progress_callback: Callable[[], None] | None = None,
    ) -> list[dict] | None:
        """Return direct fallback candidates through the shared MusicSearch path."""
        result = self.search_with_discovery_result(
            query,
            max_results=max_results,
            cancel_event=cancel_event,
            lyric_query=lyric_query,
            progress_callback=progress_callback,
        )
        return deepcopy(list(result.items)) if result.items else None

    def _confirm_uncertain_direct_result(
        self,
        item: dict,
        lyric_candidates: list[dict],
    ) -> bool:
        """Confirm a lyric fallback against the shared candidate identity policy."""
        return self._candidate_identity_matcher_component.confirm_uncertain_direct_result(
            item,
            lyric_candidates,
        )

    @staticmethod
    def _canonical_music_fallback_url(item: dict) -> str:
        """Canonicalize provider URLs before deduplicating merged fallback results."""
        return canonical_music_fallback_url(item)

    def search_candidates_with_fallback(
        self,
        candidates: list[dict],
        query: str,
        max_results: int = 5,
        cancel_event: threading.Event | None = None,
        progress_callback: Callable[[], None] | None = None,
    ) -> list[dict] | None:
        """Compatibility facade for lyrics/direct candidate search orchestration."""
        return self._candidate_search().search_candidates_with_fallback(
            candidates, query, max_results, cancel_event, progress_callback
        )

    def search(
        self,
        query: str,
        max_results: int = 5,
        cancel_event: threading.Event | None = None,
        expected: dict | None = None,
        progress_callback: Callable[[], None] | None = None,
    ) -> list[dict] | None:
        """Compatibility facade for primary audio search orchestration."""
        if (
            not isinstance(max_results, int)
            or isinstance(max_results, bool)
            or max_results < 1
        ):
            raise ValueError("max_results must be positive")
        resolved_expected = (
            expected if expected is not None else self._split_artist_title(query)
        )
        normalized_query = normalize_match_text(query)
        expected_key = (
            normalize_match_text((resolved_expected or {}).get("artist") or ""),
            normalize_match_text((resolved_expected or {}).get("title") or ""),
        )
        key = ("audio", normalized_query, expected_key)
        # Coalesced callers may request different result counts. Fetch a
        # bounded common page while keeping the cache key scoped to this caller's
        # requested limit; each caller slices the shared result independently.
        search_limit = max(10, max_results)

        def execute_search():
            search_component = getattr(self, "_music_search_component", None)
            if search_component is None:
                search_component = self._music_search()
            search_kwargs = {
                "max_results": search_limit,
                "cancel_event": cancel_event,
                "expected": resolved_expected,
                "cache_max_results": max_results,
            }
            if progress_callback is not None:
                search_kwargs["progress_callback"] = progress_callback
            return search_component.search(query, **search_kwargs)

        try:
            if cancel_event is not None:
                # Caller cancellation must not cancel a shared SingleFlight leader.
                results = execute_search()
            else:
                results = self._single_flight.do(
                    key,
                    execute_search,
                )
        except (SingleFlightCancelled, SingleFlightTimeout):
            return None
        return deepcopy(results[:max_results]) if results else None

    def _split_artist_title(self, query: str) -> dict[str, str] | None:
        """Compatibility facade for explicit artist/title parsing."""
        return self._candidate_ranking().split_artist_title(query)

    def search_candidates(
        self,
        candidates: list[dict],
        max_results: int = 5,
        cancel_event: threading.Event | None = None,
        progress_callback: Callable[[], None] | None = None,
    ) -> list[dict] | None:
        """Compatibility facade for lyrics-derived candidate search."""
        return self._candidate_search().search_candidates(
            candidates, max_results, cancel_event, progress_callback
        )

    def search_candidates_result(
        self,
        candidates: list[dict],
        max_results: int = 5,
        cancel_event: threading.Event | None = None,
        progress_callback: Callable[[], None] | None = None,
    ) -> SearchResult[dict]:
        """Compatibility facade for typed candidate search results."""
        return self._candidate_search().search_candidates_result(
            candidates, max_results, cancel_event, progress_callback
        )

    def search_candidates_with_fallback_result(
        self,
        candidates: list[dict],
        query: str,
        max_results: int = 5,
        cancel_event: threading.Event | None = None,
        progress_callback: Callable[[], None] | None = None,
    ) -> SearchResult[dict]:
        """Compatibility facade for typed candidate/fallback search results."""
        return self._candidate_search().search_candidates_with_fallback_result(
            candidates, query, max_results, cancel_event, progress_callback
        )
