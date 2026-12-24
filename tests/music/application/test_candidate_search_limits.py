from types import SimpleNamespace

import pytest

from music.application.candidate_search import CandidateSearch


@pytest.mark.parametrize("max_results", [0, -1, True, 1.5])
def test_candidate_search_fallback_rejects_non_positive_result_limit(max_results):
    search = CandidateSearch(SimpleNamespace())

    with pytest.raises(ValueError, match="max_results must be positive"):
        search.search_candidates_with_fallback(
            [], "Artist - Song", max_results=max_results
        )


@pytest.mark.parametrize(
    (
        "displayed_count",
        "found_count",
        "degraded_paths",
        "timed_out_paths",
        "expected",
    ),
    [
        (0, 3, ["lyrics_candidates"], ["lyrics_candidates"], "filtered"),
        (0, 0, ["lyrics_candidates"], ["lyrics_candidates"], "timeout"),
        (0, 0, ["lyrics_candidates"], [], "error"),
        (2, 3, ["original_query"], ["original_query"], "partial"),
        (2, 2, [], [], "success"),
        (0, 0, [], [], "no_accepted_results"),
    ],
)
def test_cascade_status_uses_received_results_before_merged_candidates(
    displayed_count, found_count, degraded_paths, timed_out_paths, expected
):
    from music.application.candidate_search import _cascade_status

    assert (
        _cascade_status(
            displayed_count=displayed_count,
            found_count=found_count,
            degraded_paths=degraded_paths,
            timed_out_paths=timed_out_paths,
        )
        == expected
    )


def test_candidate_branch_finishing_after_deadline_is_not_accepted(monkeypatch):
    from concurrent.futures import Future

    import music.application.candidate_search as candidate_search_module

    future = Future()
    wait_calls = []

    class ShortDeadline:
        def __init__(self):
            self.expires_at = float("inf")
            self._expired = False

        @classmethod
        def after(cls, _timeout):
            return cls()

        def expired(self):
            return self._expired

        def remaining_seconds(self):
            return 1.0 if not self._expired else 0.0

        def expire(self):
            import time

            self.expires_at = time.monotonic() - 0.001
            self._expired = True

    deadline = ShortDeadline()

    def complete_after_deadline(pending, *, timeout, return_when):
        wait_calls.append(True)
        deadline.expire()
        for item in pending:
            item.set_result(
                [
                    {
                        "artist": "Artist",
                        "title": "Track",
                        "url": "https://youtube.test/late",
                    }
                ]
            )
        return set(), set(pending)

    monkeypatch.setattr(candidate_search_module, "wait", complete_after_deadline)
    dependencies = SimpleNamespace(
        candidate_search_timeout=1.0,
        search_deadline=SimpleNamespace(after=lambda _timeout: deadline),
        track_identity_resolver=None,
        submit_with_context=lambda *_args, **_kwargs: future,
        search_executor=object(),
        search_lyrics_candidates=lambda *_args, **_kwargs: [],
        search_with_discovery=lambda *_args, **_kwargs: [],
        canonical_music_fallback_url=lambda item: item.get("url"),
        confirm_uncertain_direct_result=lambda *_args: False,
        filter_unwanted_variants=lambda items, _query: items,
        normalize_match_text=lambda value: str(value or "").casefold(),
        typed_provider_outcome=SimpleNamespace(),
    )

    result = CandidateSearch(dependencies).search_candidates_with_fallback(
        [{"artist": "Artist", "title": "Track", "_catalog_confirmed": True}],
        "Artist - Track",
    )

    assert wait_calls == [True]
    assert result is None


def test_candidate_provider_search_rejects_non_integer_result_limit():
    from music.application.candidate_provider_search import CandidateProviderSearch

    search = CandidateProviderSearch(SimpleNamespace())
    for max_results in (0, -1, True, 1.5):
        with pytest.raises(ValueError, match="max_results must be positive"):
            search.search_candidates([], max_results=max_results)
