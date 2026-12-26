"""Composition helpers for the MusicService bootstrap runtime."""

from __future__ import annotations

import inspect

from music.application.candidate_ranking import (
    CandidateRanking,
    CandidateRankingDependencies,
)
from music.application.candidate_search import CandidateSearch
from music.application.candidate_search_dependencies import (
    CandidateProviderSearchDependencies,
    CandidateSearchDependencies,
)
from music.application.music_search import MusicSearch, MusicSearchDependencies
from music.application.metadata_enrichment import TrackArtistEnricher
from music.application.track_identity_resolver import TrackIdentityResolver
from music.domain.identity_matching import evaluate_candidate_identity
from music.infrastructure.providers.itunes_catalog import ITunesCatalog
from music.infrastructure.provider_runtime import (
    provider_is_available,
    record_provider_failure,
)
from music.infrastructure.providers.yt_dlp_audio import (
    YtDlpAudioDependencies,
    YtDlpAudioProvider,
)
from music.domain.models.raw_track_candidate import RawTrackCandidate
from music.application.music_ranking import rank_music_results
from music.domain.results.provider_outcome import ProviderStatus
from music.domain.text_normalization import (
    normalize_match_text,
    transliterate_words,
)
from music.bootstrap.music_service_helpers import (
    clean_provider_query_part,
    filter_unwanted_variants,
    normalise_provider_track_identity,
)




class _LyricsCatalogArtistLookup:
    """Adapt the existing LRCLIB/Genius candidate lookup to the narrow artist port."""

    def __init__(self, lyrics_service) -> None:
        self._lyrics_service = lyrics_service

    def lookup_artist_candidates(
        self,
        canonical_title: str,
        *,
        query_hint: str = "",
        limit: int = 5,
        cancel_event=None,
    ) -> list[dict]:
        if cancel_event is not None and cancel_event.is_set():
            return []
        lookup_query = (
            query_hint
            if " - " in query_hint
            else canonical_title
        )
        records = self._lyrics_service.find_lyrics_candidates(
            lookup_query,
            limit=min(5, max(1, int(limit))),
            cancel_event=cancel_event,
        )
        normalized = []
        for entry in records or ():
            if cancel_event is not None and cancel_event.is_set():
                break
            if not isinstance(entry, (tuple, list)) or len(entry) != 4:
                continue
            artist, title, source, payload = entry
            if not isinstance(payload, dict):
                payload = {}
            lyrics = (
                payload.get("plainLyrics")
                or payload.get("syncedLyrics")
                or payload.get("lyrics")
                or ""
            )
            normalized.append(
                {
                    "artist": artist,
                    "title": title,
                    "source": source,
                    "duration": payload.get("duration"),
                    "lyrics": lyrics,
                }
            )
        return normalized


def _service_method(service, name):
    """Resolve patchable service methods while preserving legacy callable signatures."""
    def invoke(*args, **kwargs):
        method = getattr(service, name)
        signature_target = method
        side_effect = getattr(method, "side_effect", None)
        if callable(side_effect):
            signature_target = side_effect
        try:
            parameters = inspect.signature(signature_target).parameters
        except (TypeError, ValueError):
            parameters = None
        if parameters is not None and not any(
            parameter.kind is inspect.Parameter.VAR_KEYWORD
            for parameter in parameters.values()
        ):
            accepted = {
                parameter_name
                for parameter_name, parameter in parameters.items()
                if parameter.kind
                in {
                    inspect.Parameter.POSITIONAL_OR_KEYWORD,
                    inspect.Parameter.KEYWORD_ONLY,
                }
            }
            kwargs = {
                parameter_name: value
                for parameter_name, value in kwargs.items()
                if parameter_name in accepted
            }
        return method(*args, **kwargs)

    return invoke

def _service_executor(service, *attribute_names):
    """Resolve the first available executor without evaluating absent fallbacks."""
    for attribute_name in attribute_names:
        executor = getattr(service, attribute_name, None)
        if executor is not None:
            return executor
    raise AttributeError(
        f"{type(service).__name__} has no configured executor "
        f"({', '.join(attribute_names)})"
    )


def build_candidate_ranking(service):
    """Compose candidate ranking with identity and metadata enrichment."""
    return CandidateRanking(
        CandidateRankingDependencies(
            normalise_provider_track_identity=normalise_provider_track_identity,
            resolve_flat_candidate_metadata=_service_method(
            service, "_resolve_flat_candidate_metadata"
        ),
            filter_unwanted_variants=filter_unwanted_variants,
            rank_music_results=rank_music_results,
            assess_music_candidate=_service_method(
                service, "_assess_music_candidate"
            ),
            normalize_match_text=normalize_match_text,
            transliterate_words=transliterate_words,
            clean_provider_query_part=clean_provider_query_part,
            evaluate_candidate_identity=evaluate_candidate_identity,
            candidate_significant_title_word_count=_service_method(
                service, "_candidate_significant_title_word_count"
            ),
        )
    )


def build_music_search(service):
    """Compose primary audio search using current runtime settings."""
    return MusicSearch(
        MusicSearchDependencies(
            candidate_artist_in_title=_service_method(
                service, "_candidate_artist_in_title"
            ),
            candidate_has_explicit_artist_mismatch=_service_method(
                service, "_candidate_has_explicit_artist_mismatch"
            ),
            candidate_title_matches=_service_method(
                service, "_candidate_title_matches"
            ),
            coerce_provider_outcome=_service_method(
                service, "_coerce_provider_outcome"
            ),
            invoke_provider_outcome=_service_method(
            service, "_invoke_provider_outcome"
        ),
            normalise_provider_track_identity=_service_method(
                service, "_normalise_provider_track_identity"
            ),
            normalize_match_text=normalize_match_text,
            rank_raw_candidates=_service_method(
                service, "_rank_raw_candidates"
            ),
            rank_music_results=rank_music_results,
            search_executor=_service_executor(
                service, "_provider_io_executor", "_search_executor"
            ),
            search_soundcloud=_service_method(service, "_search_soundcloud"),
            search_youtube=_service_method(service, "_search_youtube"),
            split_artist_title=_service_method(service, "_split_artist_title"),
            submit_with_context=_service_method(service, "_submit_with_context"),
            music_cache=service._music_cache,
            get_music_cache=lambda: service._music_cache,
            provider_search_timeout=service._provider_search_timeout,
            provider_search_grace=service._provider_search_grace,
            provider_outcome=service.ProviderOutcome,
            provider_status=ProviderStatus,
            wait=service._provider_wait,
            provider_is_available=provider_is_available,
            record_provider_failure=record_provider_failure,
            evaluate_candidate_identity=evaluate_candidate_identity,
            filter_unwanted_variants=filter_unwanted_variants,
            artist_enricher=TrackArtistEnricher(
                _LyricsCatalogArtistLookup(service._lyrics_lookup_service)
                if getattr(service, "_lyrics_lookup_service", None) is not None
                else None,
                executor=_service_executor(service, "_metadata_executor"),
            ),
            extract_candidate_metadata=_service_method(
                service, "_extract_candidate_metadata"
            ),
            track_identity_resolver=TrackIdentityResolver(
                (ITunesCatalog(),),
                normalize=normalize_match_text,
            ),
        )
    )


def build_candidate_search(service):
    """Compose lyrics-derived search and its provider-specific dependency contract."""
    provider_dependencies = CandidateProviderSearchDependencies(
        candidate_search_primary_timeout=service.CANDIDATE_SEARCH_PRIMARY_TIMEOUT,
        candidate_search_timeout=service.CANDIDATE_SEARCH_TIMEOUT,
        candidate_significant_title_word_count=_service_method(
            service, "_candidate_significant_title_word_count"
        ),
        clean_provider_query_part=clean_provider_query_part,
        evaluate_candidate_identity=evaluate_candidate_identity,
        extract_candidate_metadata=_service_method(
            service, "_extract_candidate_metadata"
        ),
        filter_unwanted_variants=filter_unwanted_variants,
        invoke_provider_outcome=_service_method(
                service, "_invoke_provider_outcome"
            ),
        normalise_provider_track_identity=_service_method(
            service, "_normalise_provider_track_identity"
        ),
        normalize_match_text=normalize_match_text,
        provider_outcome=service.ProviderOutcome,
        resolve_flat_candidate_metadata=_service_method(
                service, "_resolve_flat_candidate_metadata"
            ),
        search_soundcloud=_service_method(service, "_search_soundcloud"),
        search_youtube=_service_method(service, "_search_youtube"),
        submit_candidate_provider=_service_method(
            service, "_submit_candidate_provider"
        ),
        assess_music_candidate=_service_method(
            service, "_assess_music_candidate"
        ),
        wait=service._provider_wait,
        record_provider_failure=record_provider_failure,
    )
    return CandidateSearch(
        CandidateSearchDependencies(
            candidate_search_timeout=service.CANDIDATE_SEARCH_TIMEOUT,
            canonical_music_fallback_url=service._canonical_music_fallback_url,
            confirm_uncertain_direct_result=_service_method(
                service, "_confirm_uncertain_direct_result"
            ),
            filter_unwanted_variants=filter_unwanted_variants,
            normalize_match_text=normalize_match_text,
            search_deadline=service.SearchDeadline,
            search_executor=_service_executor(
                service, "_orchestration_executor", "_search_executor"
            ),
            search_with_discovery=_service_method(service, "search_with_discovery"),
            search_with_discovery_result=_service_method(
                service, "search_with_discovery_result"
            ),
            submit_with_context=_service_method(service, "_submit_with_context"),
            typed_provider_outcome=service.TypedProviderOutcome,
            provider_search=provider_dependencies,
            search_lyrics_candidates=_service_method(service, "search_candidates"),
            track_identity_resolver=TrackIdentityResolver(
                (ITunesCatalog(),),
                normalize=normalize_match_text,
            ),
        )
    )


def build_yt_dlp_provider(service):
    """Compose the yt-dlp infrastructure adapter with runtime-owned resources."""
    return YtDlpAudioProvider(
        YtDlpAudioDependencies(
            acquire_provider_slot=service._acquire_provider_slot,
            youtube_search_semaphore=service._youtube_search_semaphore,
            youtube_rate_limiter=service._youtube_rate_limiter,
            build_ydl_options=_service_method(service, "_build_ydl_options"),
            is_allowed_music_url=service._is_allowed_music_url,
            soundcloud_search_semaphore=service._soundcloud_search_semaphore,
            soundcloud_rate_limiter=service._soundcloud_rate_limiter,
            youtube_metadata_semaphore=service._youtube_metadata_semaphore,
            search_executor=_service_executor(
                service, "_metadata_executor", "_search_executor"
            ),
            submit_with_context=_service_method(service, "_submit_with_context"),
            extract_candidate_metadata=_service_method(
                service, "_extract_candidate_metadata"
            ),
        ),
        RawTrackCandidate,
        ProviderStatus,
    )
