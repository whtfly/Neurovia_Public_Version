from threading import Event
from types import SimpleNamespace

from music.application.candidate_provider_track_processor import (
    process_provider_tracks,
)


def _dependencies():
    return SimpleNamespace(
        extract_candidate_metadata=lambda *_args: None,
        normalise_provider_track_identity=lambda track: dict(track),
        assess_music_candidate=lambda track, *_args, **_kwargs: {
            **track,
            "ranking_score": 0.9,
        },
        evaluate_candidate_identity=lambda *_args, **_kwargs: {
            "status": "confirmed",
            "reason": "artist_match",
        },
        normalize_match_text=lambda value: " ".join(
            str(value or "").casefold().split()
        ),
        candidate_significant_title_word_count=lambda _candidate: 3,
        filter_unwanted_variants=lambda _tracks, _query: True,
    )


def test_processor_appends_confirmed_tracks_and_records_invalid_payloads():
    dependencies = _dependencies()
    metadata_calls = []

    def record_metadata_call(*_args):
        metadata_calls.append(True)
        return None

    dependencies.extract_candidate_metadata = record_metadata_call
    grouped = [[]]
    dropped = {}

    process_provider_tracks(
        dependencies,
        cleaned_queries=[("Artist", "Blue River")],
        grouped=grouped,
        resolved_metadata_by_url={},
        dropped_by_reason=dropped,
        cancel_event=Event(),
        index=0,
        song={"artist": "Artist", "title": "Blue River"},
        source="YouTube",
        tracks=[
            {
                "artist": "Artist",
                "title": "Blue River",
                "url": "https://youtube.com/watch?v=blue-river",
                "is_flat": True,
            },
            "invalid track",
        ],
    )

    assert len(grouped[0]) == 1
    assert grouped[0][0]["identity_status"] == "confirmed"
    assert grouped[0][0]["matched_song"] == "Artist — Blue River"
    assert dropped == {"invalid_provider_payload": 1}
    assert metadata_calls == []


def test_processor_stops_before_processing_next_track_after_cancellation():
    cancel_event = Event()
    grouped = [[]]
    dependencies = _dependencies()
    processed = []

    def normalize(track):
        processed.append(track["url"])
        if len(processed) == 1:
            cancel_event.set()
        return dict(track)

    dependencies.normalise_provider_track_identity = normalize

    process_provider_tracks(
        dependencies,
        cleaned_queries=[("Artist", "Blue River")],
        grouped=grouped,
        resolved_metadata_by_url={},
        dropped_by_reason={},
        cancel_event=cancel_event,
        index=0,
        song={"artist": "Artist", "title": "Blue River"},
        source="YouTube",
        tracks=[
            {
                "artist": "Artist",
                "title": "Blue River",
                "url": "https://youtube.com/watch?v=one",
            },
            {
                "artist": "Artist",
                "title": "Blue River",
                "url": "https://youtube.com/watch?v=two",
            },
        ],
    )

    assert processed == ["https://youtube.com/watch?v=one"]
    assert grouped == [[]]


def test_processor_skips_metadata_lookup_for_parsed_provider_identity():
    dependencies = _dependencies()

    def normalize(track):
        return {
            **track,
            "artist": "Artist",
            "title": "Blue River",
            "provider_title": "Artist - Blue River",
        }

    dependencies.normalise_provider_track_identity = normalize
    metadata_calls = []

    def unexpected_metadata_lookup(*_args):
        metadata_calls.append(True)
        raise AssertionError("parsed artist/title must not trigger metadata lookup")

    dependencies.extract_candidate_metadata = unexpected_metadata_lookup
    grouped = [[]]

    process_provider_tracks(
        dependencies,
        cleaned_queries=[("Artist", "Blue River")],
        grouped=grouped,
        resolved_metadata_by_url={},
        dropped_by_reason={},
        cancel_event=Event(),
        index=0,
        song={"artist": "Artist", "title": "Blue River"},
        source="YouTube",
        tracks=[
            {
                "artist": "YouTube",
                "title": "Artist - Blue River",
                "url": "https://youtube.com/watch?v=blue-river",
                "is_flat": True,
            }
        ],
    )

    assert len(grouped[0]) == 1
    assert grouped[0][0]["artist"] == "Artist"
    assert metadata_calls == []


def test_processor_skips_metadata_for_exact_distinctive_title_without_artist():
    dependencies = _dependencies()
    metadata_calls = []

    def unexpected_metadata_lookup(*_args):
        metadata_calls.append(True)
        raise AssertionError("distinctive exact title does not need metadata lookup")

    dependencies.extract_candidate_metadata = unexpected_metadata_lookup
    dependencies.evaluate_candidate_identity = lambda *_args, **_kwargs: {
        "status": "uncertain",
        "reason": "artist_metadata_missing",
    }
    grouped = [[]]

    process_provider_tracks(
        dependencies,
        cleaned_queries=[("Artist", "Blue River in the Morning")],
        grouped=grouped,
        resolved_metadata_by_url={},
        dropped_by_reason={},
        cancel_event=Event(),
        index=0,
        song={"artist": "Artist", "title": "Blue River in the Morning"},
        source="YouTube",
        tracks=[
            {
                "title": "Blue River in the Morning",
                "url": "https://youtube.com/watch?v=blue-river",
                "is_flat": True,
            }
        ],
    )

    assert len(grouped[0]) == 1
    assert grouped[0][0]["identity_reason"] == "exact_distinctive_title"
    assert metadata_calls == []


def test_missing_artist_verdict_is_provisional_and_enriched_later():
    dependencies = _dependencies()
    metadata_calls = []

    def unexpected_metadata_lookup(*_args):
        metadata_calls.append(True)
        raise AssertionError("candidate loop must defer metadata enrichment")

    dependencies.extract_candidate_metadata = unexpected_metadata_lookup
    dependencies.evaluate_candidate_identity = lambda *_args, **_kwargs: {
        "status": "rejected",
        "reason": "artist_metadata_missing",
    }
    dependencies.candidate_significant_title_word_count = lambda _candidate: 2
    grouped = [[]]
    dropped = {}

    process_provider_tracks(
        dependencies,
        cleaned_queries=[("Artist", "Blue River")],
        grouped=grouped,
        resolved_metadata_by_url={},
        dropped_by_reason=dropped,
        cancel_event=Event(),
        index=0,
        song={"artist": "Artist", "title": "Blue River"},
        source="YouTube",
        tracks=[
            {
                "title": "Blue River (IBYP)",
                "url": "https://youtube.com/watch?v=blue-river",
                "is_flat": True,
            }
        ],
    )

    assert metadata_calls == []
    assert len(grouped[0]) == 1
    assert grouped[0][0]["identity_status"] == "uncertain"
    assert grouped[0][0]["identity_reason"] == "artist_metadata_missing"
    assert dropped == {}


def test_processor_still_rejects_explicit_artist_mismatch():
    grouped = [[]]
    dropped = {}
    dependencies = _dependencies()
    dependencies.evaluate_candidate_identity = lambda *_args, **_kwargs: {
        "status": "rejected",
        "reason": "artist_mismatch",
    }

    process_provider_tracks(
        dependencies,
        cleaned_queries=[("Artist", "Blue River")],
        grouped=grouped,
        resolved_metadata_by_url={},
        dropped_by_reason=dropped,
        cancel_event=Event(),
        index=0,
        song={"artist": "Artist", "title": "Blue River"},
        source="YouTube",
        tracks=[
            {
                "artist": "Different Artist",
                "title": "Blue River",
                "url": "https://youtube.com/watch?v=wrong-artist",
            }
        ],
    )

    assert grouped == [[]]
    assert dropped == {"identity_artist_mismatch": 1}


def test_processor_isolates_one_malformed_candidate_from_valid_candidates():
    dependencies = _dependencies()
    original_normalize = dependencies.normalise_provider_track_identity

    def normalize(track):
        if track.get("url", "").endswith("=bad"):
            raise ValueError("malformed provider candidate")
        return original_normalize(track)

    dependencies.normalise_provider_track_identity = normalize
    grouped = [[]]
    dropped = {}

    process_provider_tracks(
        dependencies,
        cleaned_queries=[("Artist", "Blue River")],
        grouped=grouped,
        resolved_metadata_by_url={},
        dropped_by_reason=dropped,
        cancel_event=Event(),
        index=0,
        song={"artist": "Artist", "title": "Blue River"},
        source="YouTube",
        tracks=[
            {
                "artist": "Artist",
                "title": "Blue River",
                "url": "https://youtube.com/watch?v=bad",
            },
            {
                "artist": "Artist",
                "title": "Blue River",
                "url": "https://youtube.com/watch?v=good",
            },
        ],
    )

    assert len(grouped[0]) == 1
    assert grouped[0][0]["url"].endswith("=good")
    assert dropped == {"candidate_processing_error": 1}
