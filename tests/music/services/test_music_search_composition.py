"""Composition tests for primary music search dependencies."""

from music.application.music_ranking import rank_music_results
from music.bootstrap.runtime import MusicService
from music.bootstrap.music_service_factories import (
    build_candidate_search,
    build_music_search,
)


def test_music_search_receives_canonical_two_wave_dependencies():
    service = MusicService()
    try:
        music_search = build_music_search(service)
        dependencies = music_search._dependencies

        assert dependencies.rank_music_results is rank_music_results
        assert dependencies.provider_search_timeout == 11
        assert dependencies.provider_search_grace == 0
        assert not hasattr(dependencies, "deobfuscated_text_variants")
    finally:
        service.shutdown()


def test_candidate_search_receives_provider_wait_dependency():
    service = MusicService()
    try:
        candidate_search = build_candidate_search(service)

        assert candidate_search._dependencies.candidate_search_timeout == 15.5
        assert candidate_search._dependencies.provider_search.candidate_search_primary_timeout == 7
        assert (
            candidate_search._dependencies.provider_search.wait
            is service._provider_wait
        )
    finally:
        service.shutdown()


def test_direct_fallback_reuses_primary_music_search_pipeline():
    service = object.__new__(MusicService)
    captured = {}

    class FakeMusicSearch:
        def search(self, query, **kwargs):
            captured["query"] = query
            captured.update(kwargs)
            return [{"title": "Lyric fallback", "url": "https://youtube.com/watch?v=one"}]

    service._music_search_component = FakeMusicSearch()
    service._single_flight = None

    result = service.search_with_discovery(
        "original lyric fragment",
        max_results=2,
        lyric_query=True,
    )

    assert result == [
        {
            "title": "Lyric fallback",
            "url": "https://youtube.com/watch?v=one",
            "identity_status": "uncertain",
            "identity_reason": "direct_lyric_query_fallback",
        }
    ]
    assert captured["query"] == "original lyric fragment"
    assert captured["expected"] == {}
    assert captured["allow_unverified"] is True
    assert captured["cache_max_results"] == 2


def test_direct_fallback_result_preserves_provider_degradation():
    from music.domain.results.provider_outcome import ProviderOutcome, ProviderStatus
    from music.domain.results.search_result import SearchResult

    service = object.__new__(MusicService)

    class FakeMusicSearch:
        def search(self, query, **kwargs):
            assert query == "raw lyric fragment"
            assert kwargs["allow_unverified"] is True
            return SearchResult(
                primary=(
                    {
                        "title": "Possible lyric match",
                        "url": "https://youtube.com/watch?v=possible",
                    },
                ),
                outcome=ProviderOutcome.partial(
                    "audio",
                    [{"title": "Possible lyric match"}],
                    error_type="ProviderTimeout",
                    retryable=True,
                ),
                metadata={
                    "partial_degraded": True,
                    "providers": (
                        {"provider": "YouTube", "outcome": "timeout"},
                        {"provider": "SoundCloud", "outcome": "ok"},
                    ),
                },
            )

    service._music_search_component = FakeMusicSearch()
    service._single_flight = None

    result = service.search_with_discovery_result(
        "raw lyric fragment",
        max_results=1,
        lyric_query=True,
    )

    assert isinstance(result, SearchResult)
    assert result.outcome.status is ProviderStatus.PARTIAL
    assert result.metadata["partial_degraded"] is True
    assert result.items[0]["identity_status"] == "uncertain"
    assert result.items[0]["identity_reason"] == "direct_lyric_query_fallback"
