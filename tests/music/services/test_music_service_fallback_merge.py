from concurrent.futures import ThreadPoolExecutor
import time

from music.application.candidate_search import CandidateSearch
from music.application.candidate_search_dependencies import CandidateSearchDependencies
from music.domain.models.search_deadline import SearchDeadline


def test_fast_original_query_does_not_cancel_lyrics_candidate_branch():
    lyrics_candidate = {
        "url": "https://audio.test/lyrics-confirmed",
        "artist": "Artist",
        "title": "Song",
        "identity_status": "confirmed",
        "ranking_score": 0.95,
    }
    uncertain_direct = {
        "url": "https://audio.test/direct-uncertain",
        "artist": "Other",
        "title": "Track",
        "identity_status": "uncertain",
        "ranking_score": 0.99,
    }

    def search_lyrics(_candidates, _limit, _cancel_event):
        time.sleep(0.03)
        return [lyrics_candidate]

    def search_direct(_query, _limit, _cancel_event):
        return [uncertain_direct]

    with ThreadPoolExecutor(max_workers=2) as executor:
        dependencies = CandidateSearchDependencies(
            candidate_search_timeout=1.0,
            canonical_music_fallback_url=lambda item: item["url"],
            confirm_uncertain_direct_result=lambda _item, _candidates: False,
            filter_unwanted_variants=lambda items, _query: items,
            normalize_match_text=lambda value: " ".join(str(value).casefold().split()),
            search_deadline=SearchDeadline,
            search_executor=executor,
            search_with_discovery=search_direct,
            submit_with_context=lambda pool, fn, *args, **kwargs: pool.submit(
                fn, *args, **kwargs
            ),
            typed_provider_outcome=None,
            provider_search=None,
            search_lyrics_candidates=search_lyrics,
        )
        result = CandidateSearch(dependencies).search_candidates_with_fallback(
            [], "original query", max_results=5
        )

    assert result == [lyrics_candidate]
