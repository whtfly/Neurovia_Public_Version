"""Narrow dependency contracts for lyrics-derived candidate search."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any


@dataclass(frozen=True)
class CandidateProviderSearchDependencies:
    """Provider, metadata, and identity capabilities for lyric candidate search."""

    candidate_search_primary_timeout: Any
    candidate_search_timeout: Any
    candidate_significant_title_word_count: Any
    clean_provider_query_part: Any
    evaluate_candidate_identity: Any
    extract_candidate_metadata: Any
    filter_unwanted_variants: Any
    invoke_provider_outcome: Any
    normalise_provider_track_identity: Any
    normalize_match_text: Any
    provider_outcome: Any
    resolve_flat_candidate_metadata: Any
    search_soundcloud: Any
    search_youtube: Any
    submit_candidate_provider: Any
    assess_music_candidate: Any
    wait: Any = None
    record_provider_failure: Any = None


@dataclass(frozen=True)
class CandidateSearchDependencies:
    """Orchestration capabilities for combining candidate and direct search."""

    candidate_search_timeout: Any
    canonical_music_fallback_url: Any
    confirm_uncertain_direct_result: Any
    filter_unwanted_variants: Any
    normalize_match_text: Any
    search_deadline: Any
    search_executor: Any
    search_with_discovery: Any
    submit_with_context: Any
    typed_provider_outcome: Any
    provider_search: CandidateProviderSearchDependencies
    search_lyrics_candidates: Any = None
    track_identity_resolver: Any = None
    search_with_discovery_result: Any = None
