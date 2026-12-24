import logging
from concurrent.futures import Future
from threading import Event
from types import SimpleNamespace

from music.application.candidate_search import CandidateSearch
from music.domain.models.search_deadline import SearchDeadline


def _candidate_search(lyrics_results, direct_results):
    def submit_with_context(_executor, function, *args, **kwargs):
        future = Future()
        future.set_result(function(*args, **kwargs))
        return future

    dependencies = SimpleNamespace(
        search_deadline=SearchDeadline,
        candidate_search_timeout=1.0,
        track_identity_resolver=None,
        submit_with_context=submit_with_context,
        search_executor=None,
        search_lyrics_candidates=lambda *_args, **_kwargs: lyrics_results,
        search_with_discovery=lambda *_args, **_kwargs: direct_results,
        confirm_uncertain_direct_result=lambda *_args: False,
        canonical_music_fallback_url=lambda item: item.get("url"),
        normalize_match_text=lambda value: str(value or "").casefold(),
        filter_unwanted_variants=lambda results, _query: results,
    )
    return CandidateSearch(dependencies)


def test_fallback_merge_keeps_distinct_recording_versions_with_same_duration():
    lyrics = [
        {
            "artist": "Artist",
            "title": "Song",
            "version_type": "original",
            "duration": 180,
            "url": "yt://original",
            "identity_status": "confirmed",
            "ranking_score": 0.9,
        }
    ]
    direct = [
        {
            "artist": "Artist",
            "title": "Song",
            "version_type": "live",
            "duration": 180,
            "url": "yt://live",
            "identity_status": "confirmed",
            "ranking_score": 0.8,
        }
    ]

    result = _candidate_search(lyrics, direct).search_candidates_with_fallback(
        [],
        "Artist Song",
        max_results=5,
        cancel_event=Event(),
    )

    assert {item["version_type"] for item in result} == {"original", "live"}
    assert len(result) == 2


def test_fallback_ignores_malformed_branch_payload_and_keeps_valid_results():
    direct = [
        {
            "artist": "Artist",
            "title": "Song",
            "version_type": "original",
            "duration": 180,
            "url": "yt://original",
            "identity_status": "confirmed",
            "ranking_score": float("inf"),
        }
    ]

    result = _candidate_search("not-a-list", direct).search_candidates_with_fallback(
        [],
        "Artist Song",
        max_results=5,
        cancel_event=Event(),
    )

    assert result == direct


def test_direct_fallback_rejects_results_without_confirmed_identity_status():
    direct = [
        {
            "artist": "Artist",
            "title": "Song",
            "url": "https://youtube.com/watch?v=unverified",
            "source": "YouTube",
        }
    ]

    result = _candidate_search([], direct).search_candidates_with_fallback(
        [],
        "some lyric fragment",
        max_results=5,
    )

    assert result is None


def test_typed_candidate_result_does_not_promote_missing_identity_status():
    from music.application.candidate_search import CandidateSearch

    class TypedOutcome:
        @staticmethod
        def ok(provider, items):
            return ("ok", provider, items)

        @staticmethod
        def partial(provider, items, *, error_type):
            return ("partial", provider, items, error_type)

        @staticmethod
        def empty(provider):
            return ("empty", provider, ())

    class SearchWithUnverifiedResult(CandidateSearch):
        def search_candidates(self, *_args, **_kwargs):
            return [
                {
                    "artist": "Artist",
                    "title": "Unverified",
                    "url": "https://youtube.com/watch?v=unverified",
                },
                {
                    "artist": "Artist",
                    "title": "Verified",
                    "url": "https://youtube.com/watch?v=verified",
                    "identity_status": "confirmed",
                },
            ]

    search = SearchWithUnverifiedResult(
        SimpleNamespace(typed_provider_outcome=TypedOutcome)
    )

    result = search.search_candidates_result([])

    assert [item["title"] for item in result.primary] == ["Verified"]
    assert result.alternatives == ()


def test_fast_direct_result_does_not_cancel_slow_lyrics_candidate_branch():
    from concurrent.futures import ThreadPoolExecutor
    import time

    direct_finished = Event()
    lyrics_finished = Event()
    lyrics_candidate = {
        "artist": "Verified Artist",
        "title": "Verified Song",
        "url": "https://youtube.com/watch?v=lyrics",
        "identity_status": "confirmed",
        "ranking_score": 0.95,
    }
    direct_candidate = {
        "artist": "Other Artist",
        "title": "Uncertain Song",
        "url": "https://youtube.com/watch?v=direct",
        "identity_status": "uncertain",
        "ranking_score": 0.8,
    }

    def submit_with_context(executor, function, *args, **kwargs):
        return executor.submit(function, *args, **kwargs)

    def search_lyrics(*_args, **_kwargs):
        direct_finished.wait(timeout=0.5)
        time.sleep(0.03)
        lyrics_finished.set()
        return [lyrics_candidate]

    def search_direct(*_args, **_kwargs):
        direct_finished.set()
        return [direct_candidate]

    dependencies = SimpleNamespace(
        search_deadline=SearchDeadline,
        candidate_search_timeout=0.5,
        track_identity_resolver=None,
        submit_with_context=submit_with_context,
        search_executor=None,
        search_lyrics_candidates=search_lyrics,
        search_with_discovery=search_direct,
        confirm_uncertain_direct_result=lambda *_args: False,
        canonical_music_fallback_url=lambda item: item.get("url"),
        normalize_match_text=lambda value: str(value or "").casefold(),
        filter_unwanted_variants=lambda results, _query: results,
    )
    with ThreadPoolExecutor(max_workers=2) as executor:
        dependencies.search_executor = executor
        result = CandidateSearch(dependencies).search_candidates_with_fallback(
            [],
            "remembered lyric fragment",
            max_results=5,
        )

    assert direct_finished.is_set()
    assert lyrics_finished.is_set()
    assert result == [lyrics_candidate]


def test_cascade_summary_preserves_degraded_direct_provider_outcome(caplog):
    from music.domain.results.search_result import SearchResult

    direct = SearchResult(
        primary=(
            {
                "artist": "Artist",
                "title": "Song",
                "url": "https://youtube.com/watch?v=verified",
                "identity_status": "confirmed",
                "ranking_score": 0.9,
            },
        ),
        metadata={
            "partial_degraded": True,
            "providers": (
                {"provider": "SoundCloud", "outcome": "timeout"},
                {"provider": "YouTube", "outcome": "ok"},
            ),
        },
    )

    assert direct.metadata["partial_degraded"] is True

    with caplog.at_level(logging.INFO, logger="music.provider"):
        result = _candidate_search([], direct).search_candidates_with_fallback(
            [],
            "Artist Song",
            max_results=5,
        )

    assert len(result) == 1
    assert "[MUSIC][AUDIO][CASCADE_COMPLETE] outcome=partial" in caplog.text
    assert "degraded_paths=original_query" in caplog.text
    assert "timed_out_paths=original_query" in caplog.text


def test_cascade_summary_preserves_timeout_when_direct_search_has_no_candidates(caplog):
    from music.domain.results.search_result import SearchResult

    direct = SearchResult(
        metadata={
            "partial_degraded": True,
            "providers": (
                {"provider": "SoundCloud", "outcome": "timeout"},
                {"provider": "YouTube", "outcome": "empty"},
            ),
        },
    )

    with caplog.at_level(logging.INFO, logger="music.provider"):
        result = _candidate_search([], direct).search_candidates_with_fallback(
            [],
            "Artist Song",
            max_results=5,
        )

    assert result is None
    assert "[MUSIC][AUDIO][CASCADE_COMPLETE] outcome=timeout" in caplog.text
    assert "degraded_paths=original_query" in caplog.text
    assert "timed_out_paths=original_query" in caplog.text


def test_confirmed_lyrics_results_cancel_unneeded_slow_direct_fallback():
    from concurrent.futures import ThreadPoolExecutor

    direct_started = Event()
    direct_cancelled = Event()
    lyrics_candidates = [
        {
            "artist": "Artist",
            "title": f"Song {index}",
            "url": f"https://youtube.com/watch?v=lyrics-{index}",
            "identity_status": "confirmed",
            "ranking_score": 0.95 - index * 0.01,
        }
        for index in range(3)
    ]

    def submit_with_context(executor, function, *args, **kwargs):
        return executor.submit(function, *args, **kwargs)

    def search_lyrics(*_args, **_kwargs):
        assert direct_started.wait(timeout=0.5)
        return lyrics_candidates

    def search_direct(_query, _max_results, cancel_event):
        direct_started.set()
        if cancel_event.wait(timeout=1.0):
            direct_cancelled.set()
        return []

    dependencies = SimpleNamespace(
        search_deadline=SearchDeadline,
        candidate_search_timeout=1.0,
        track_identity_resolver=None,
        submit_with_context=submit_with_context,
        search_executor=None,
        search_lyrics_candidates=search_lyrics,
        search_with_discovery=search_direct,
        confirm_uncertain_direct_result=lambda *_args: False,
        canonical_music_fallback_url=lambda item: item.get("url"),
        normalize_match_text=lambda value: str(value or "").casefold(),
        filter_unwanted_variants=lambda results, _query: results,
    )

    with ThreadPoolExecutor(max_workers=2) as executor:
        dependencies.search_executor = executor
        result = CandidateSearch(dependencies).search_candidates_with_fallback(
            [],
            "Artist Song",
            max_results=2,
        )

    assert direct_started.is_set()
    assert direct_cancelled.wait(timeout=0.5)
    assert result is not None
    assert [item["title"] for item in result] == ["Song 0", "Song 1"]
