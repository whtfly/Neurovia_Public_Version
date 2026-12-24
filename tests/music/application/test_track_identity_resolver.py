from music.application.track_identity_resolver import TrackIdentityResolver
from music.domain.models.search_deadline import SearchDeadline
from music.domain.models.track_identity import TrackCandidate
from music.domain.results.provider_outcome import ProviderOutcome, ProviderStatus


class _Catalog:
    provider_name = "itunes"

    def __init__(self, outcome):
        self.outcome = outcome
        self.calls = []

    def search(self, query, *, limit, deadline):
        self.calls.append((query, limit, deadline))
        return self.outcome


def _normalize(value):
    return " ".join(
        "".join(char.casefold() if char.isalnum() else " " for char in value).split()
    )


def test_structured_query_attaches_catalog_identity_to_matching_candidate():
    catalog = _Catalog(
        ProviderOutcome.ok(
            "itunes",
            [
                TrackCandidate(
                    artist="The Artist",
                    title="The Song",
                    provider="itunes",
                    provider_track_id="123",
                    album="Album",
                    duration_seconds=184,
                    explicit=True,
                )
            ],
        )
    )
    resolver = TrackIdentityResolver((catalog,), normalize=_normalize)
    candidates = [
        {"artist": "The Artist", "title": "The Song", "url": "genius://song"},
        {"artist": "Other Artist", "title": "Other Song", "url": "genius://other"},
    ]

    result = resolver.resolve_candidates(
        "The Artist — The Song",
        candidates,
        deadline=SearchDeadline.after(3),
    )

    assert len(catalog.calls) == 1
    assert result == [
        {
            "artist": "The Artist",
            "title": "The Song",
            "url": "genius://song",
            "_catalog_confirmed": True,
            "_canonical_identity": {
                "artist": "The Artist",
                "title": "The Song",
                "confidence": 0.9,
                "isrc": None,
                "album": "Album",
                "duration_seconds": 184,
                "explicit": True,
                "provider_ids": (("itunes", "123"),),
            },
        }
    ]


def test_lyric_fragment_does_not_call_structured_catalogue():
    catalog = _Catalog(ProviderOutcome.empty("itunes"))
    resolver = TrackIdentityResolver((catalog,), normalize=_normalize)
    candidates = [{"artist": "The Artist", "title": "The Song"}]

    result = resolver.resolve_candidates(
        "I remember these words from the chorus",
        candidates,
        deadline=SearchDeadline.after(3),
    )

    assert result is candidates
    assert catalog.calls == []


def test_catalogue_miss_preserves_existing_lyric_candidates():
    catalog = _Catalog(ProviderOutcome.empty("itunes"))
    resolver = TrackIdentityResolver((catalog,), normalize=_normalize)
    candidates = [{"artist": "The Artist", "title": "The Song"}]

    result = resolver.resolve_candidates(
        "The Artist - The Song",
        candidates,
        deadline=SearchDeadline.after(3),
    )

    assert result is candidates
    assert len(catalog.calls) == 1


def test_catalogue_failure_does_not_discard_lyric_candidates():
    catalog = _Catalog(ProviderOutcome.failure("itunes", ProviderStatus.TIMEOUT))
    resolver = TrackIdentityResolver((catalog,), normalize=_normalize)
    candidates = [{"artist": "The Artist", "title": "The Song"}]

    result = resolver.resolve_candidates(
        "The Artist - The Song",
        candidates,
        deadline=SearchDeadline.after(3),
    )

    assert result is candidates


def test_candidate_search_uses_resolved_candidates_before_audio_discovery():
    from concurrent.futures import ThreadPoolExecutor
    from types import SimpleNamespace

    from music.application.candidate_search import CandidateSearch
    from music.application.candidate_search_dependencies import (
        CandidateSearchDependencies,
    )
    from music.domain.models.search_deadline import SearchDeadline

    executor = ThreadPoolExecutor(max_workers=2)
    original = [{"artist": "Artist A", "title": "Track A"}]
    resolved = [{**original[0], "_catalog_confirmed": True}]
    observed = {}

    class _Resolver:
        def resolve_candidates(self, query, candidates, *, deadline):
            observed["query"] = query
            observed["input"] = candidates
            observed["deadline"] = deadline
            return resolved

    audio_results = [{"title": "Track A", "url": "https://youtube.com/watch?v=a"}]

    def lyrics_audio_search(candidates, *_args, **_kwargs):
        observed["audio_candidates"] = candidates
        return audio_results

    dependencies = CandidateSearchDependencies(
        candidate_search_timeout=2,
        canonical_music_fallback_url=lambda item: item["url"],
        confirm_uncertain_direct_result=lambda *_args: False,
        filter_unwanted_variants=lambda items, _query: items,
        normalize_match_text=_normalize,
        search_deadline=SearchDeadline,
        search_executor=executor,
        search_with_discovery=lambda *_args: (_ for _ in ()).throw(
            AssertionError("direct fallback should be skipped")
        ),
        submit_with_context=lambda pool, function, *args, **kwargs: pool.submit(
            function, *args, **kwargs
        ),
        typed_provider_outcome=None,
        provider_search=SimpleNamespace(),
        search_lyrics_candidates=lyrics_audio_search,
        track_identity_resolver=_Resolver(),
    )
    try:
        result = CandidateSearch(dependencies).search_candidates_with_fallback(
            original,
            "Artist A - Track A",
        )
    finally:
        executor.shutdown(wait=True)

    assert observed["query"] == "Artist A - Track A"
    assert observed["input"] is original
    assert observed["audio_candidates"] is resolved
    assert result == audio_results


def test_catalogue_can_seed_structured_search_when_lyrics_candidates_are_missing():
    catalog = _Catalog(
        ProviderOutcome.ok(
            "itunes",
            [
                TrackCandidate(
                    artist="The Artist",
                    title="The Song",
                    provider="itunes",
                    provider_track_id="123",
                    duration_seconds=184,
                )
            ],
        )
    )
    resolver = TrackIdentityResolver((catalog,), normalize=_normalize)

    result = resolver.resolve_candidates(
        "The Artist - The Song",
        [],
        deadline=SearchDeadline.after(3),
    )

    assert len(result) == 1
    assert result[0]["artist"] == "The Artist"
    assert result[0]["title"] == "The Song"
    assert result[0]["_catalog_confirmed"] is True
    assert result[0]["duration"] == 184
    assert result[0]["_canonical_identity"]["provider_ids"] == (("itunes", "123"),)


def test_catalogue_seed_replaces_contradictory_lyric_candidates():
    catalog = _Catalog(
        ProviderOutcome.ok(
            "itunes",
            [
                TrackCandidate(
                    artist="The Artist",
                    title="The Song",
                    provider="itunes",
                )
            ],
        )
    )
    resolver = TrackIdentityResolver((catalog,), normalize=_normalize)
    candidates = [{"artist": "Wrong Artist", "title": "Wrong Song"}]

    result = resolver.resolve_candidates(
        "The Artist - The Song",
        candidates,
        deadline=SearchDeadline.after(3),
    )

    assert len(result) == 1
    assert result[0]["artist"] == "The Artist"
    assert result[0]["title"] == "The Song"
    assert result[0]["_catalog_confirmed"] is True


def test_identity_evaluation_rejects_original_for_requested_remix():
    from music.domain.identity_matching import evaluate_candidate_identity

    result = evaluate_candidate_identity(
        {"title": "The Song"},
        {"title": "The Song (Remix)"},
    )

    assert result == {"status": "rejected", "reason": "title_mismatch"}


def test_identity_evaluation_allows_missing_feature_credit():
    from music.domain.identity_matching import evaluate_candidate_identity

    result = evaluate_candidate_identity(
        {"title": "The Song"},
        {"title": "The Song (feat. Guest Artist)"},
    )

    assert result == {"status": "confirmed", "reason": "title_match"}


def test_identity_evaluation_rejects_extra_distinctive_title_words():
    from music.domain.identity_matching import evaluate_candidate_identity

    result = evaluate_candidate_identity(
        {"title": "Blue River and the Storm"},
        {"title": "Blue River"},
    )

    assert result == {"status": "rejected", "reason": "title_mismatch"}


def test_identity_evaluation_allows_explicit_artist_title_prefix():
    from music.domain.identity_matching import evaluate_candidate_identity

    result = evaluate_candidate_identity(
        {"title": "The Artist - The Song", "artist": "The Artist"},
        {"title": "The Song", "artist": "The Artist"},
    )

    assert result == {"status": "confirmed", "reason": "artist_match"}
