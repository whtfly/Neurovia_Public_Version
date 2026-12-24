"""Compatibility checks for the legacy MusicService import path."""

import music.bootstrap.runtime as music_runtime
from music.bootstrap.music_service_media_facade import MusicServiceMediaFacade
from music.bootstrap.music_service_provider_facade import MusicServiceProviderFacade
from music.bootstrap.music_service_search_facade import MusicServiceSearchFacade


def test_music_service_keeps_the_complete_facade_method_surface():
    """Every method declared by a compatibility facade remains reachable."""
    facade_types = (
        MusicServiceProviderFacade,
        MusicServiceSearchFacade,
        MusicServiceMediaFacade,
    )

    for facade_type in facade_types:
        for method_name, member in vars(facade_type).items():
            if method_name.startswith("__") or not callable(member):
                continue
            assert callable(
                getattr(music_runtime.MusicService, method_name, None)
            ), f"MusicService is missing {facade_type.__name__}.{method_name}"


def test_music_service_keeps_runtime_compatibility_attributes():
    """Legacy patch points and class-level helpers remain available."""
    expected_attributes = (
        "CANDIDATE_SEARCH_TIMEOUT",
        "CANDIDATE_SEARCH_PRIMARY_TIMEOUT",
        "SearchDeadline",
        "ProviderOutcome",
        "TypedProviderOutcome",
        "_assess_music_candidate",
        "_provider_wait",
        "_audio_downloader_class",
        "_download_slot_wait_timeout",
        "_download_timeout_seconds",
        "_provider_search_timeout",
        "_provider_search_grace",
        "_candidate_identity_matcher",
        "_filter_relevant_candidates",
        "_candidate_significant_title_word_count",
        "_candidate_title_overlap",
        "_candidate_artist_in_title",
        "_candidate_has_explicit_artist_mismatch",
        "_candidate_title_matches",
        "_is_allowed_music_url",
    )
    for attribute_name in expected_attributes:
        assert hasattr(music_runtime.MusicService, attribute_name), (
            f"MusicService is missing runtime compatibility attribute {attribute_name}"
        )
