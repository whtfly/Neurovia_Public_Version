"""Tests for primary provider candidate processing."""

from types import SimpleNamespace

from music.application.music_search_candidates import prepare_primary_results


def test_prepare_primary_results_interleaves_and_deduplicates_provider_pages():
    dependencies = SimpleNamespace(
        normalise_provider_track_identity=lambda item: dict(item, normalized=True),
        rank_music_results=lambda items, query, expected: items,
        candidate_title_matches=lambda item, expected: True,
        candidate_has_explicit_artist_mismatch=lambda item, artist: False,
        candidate_artist_in_title=lambda artist, title: False,
        normalize_match_text=lambda value: " ".join(
            str(value or "").casefold().split()
        ),
    )
    youtube = [
        {"url": "https://example.test/y1", "title": "Y1"},
        {"url": "https://example.test/shared", "title": "Shared"},
    ]
    soundcloud = [
        {"url": "https://example.test/s1", "title": "S1"},
        {"url": "https://example.test/shared", "title": "Duplicate"},
    ]

    original, raw, preliminary, selected = prepare_primary_results(
        youtube, soundcloud, "query", None, 2, dependencies
    )

    assert [item["title"] for item in original] == ["Y1", "S1", "Shared"]
    assert [item["title"] for item in raw] == ["Y1", "S1", "Shared"]
    assert all(item["normalized"] for item in raw)
    assert preliminary == raw
    assert selected == raw[:2]


def test_prepare_primary_results_applies_explicit_artist_and_title_constraints():
    dependencies = SimpleNamespace(
        normalise_provider_track_identity=lambda item: dict(item),
        rank_music_results=lambda items, query, expected: items,
        candidate_title_matches=lambda item, expected: (
            item["title"] == expected["title"]
        ),
        candidate_has_explicit_artist_mismatch=lambda item, artist: (
            item.get("artist") not in {None, artist}
        ),
        candidate_artist_in_title=lambda artist, title: artist in title,
        normalize_match_text=lambda value: " ".join(
            str(value or "").casefold().split()
        ),
    )
    youtube = [
        {"url": "https://example.test/match", "artist": "Artist", "title": "Song"},
        {
            "url": "https://example.test/wrong-title",
            "artist": "Artist",
            "title": "Other",
        },
        {"url": "https://example.test/wrong-artist", "artist": "Else", "title": "Song"},
    ]

    original, raw, preliminary, selected = prepare_primary_results(
        youtube,
        [],
        "Artist - Song",
        {"artist": "Artist", "title": "Song"},
        5,
        dependencies,
    )

    assert len(original) == 3
    assert len(raw) == 3
    assert [item["url"] for item in preliminary] == ["https://example.test/match"]
    assert selected == preliminary


def test_prepare_primary_results_discards_malformed_provider_items():
    dependencies = SimpleNamespace(
        normalise_provider_track_identity=lambda item: dict(item),
        rank_music_results=lambda items, query, expected: items,
        candidate_title_matches=lambda item, expected: True,
        candidate_has_explicit_artist_mismatch=lambda item, artist: False,
        candidate_artist_in_title=lambda artist, title: False,
        normalize_match_text=lambda value: " ".join(
            str(value or "").casefold().split()
        ),
    )
    youtube = [
        None,
        "not-a-track",
        {"url": ["not", "a", "url"], "title": "Malformed URL"},
        {"url": "  https://example.test/valid  ", "title": "Valid"},
    ]

    original, raw, preliminary, selected = prepare_primary_results(
        youtube, [], "query", None, 5, dependencies
    )

    assert original == [{"url": "  https://example.test/valid  ", "title": "Valid"}]
    assert raw == original
    assert preliminary == raw
    assert selected == raw


def test_prepare_primary_results_preserves_raw_lyric_fallback_when_unranked():
    dependencies = SimpleNamespace(
        normalise_provider_track_identity=lambda item: dict(item, normalized=True),
        rank_music_results=lambda items, query, expected: [],
        candidate_title_matches=lambda item, expected: False,
        candidate_has_explicit_artist_mismatch=lambda item, artist: False,
        candidate_artist_in_title=lambda artist, title: False,
        normalize_match_text=lambda value: " ".join(
            str(value or "").casefold().split()
        ),
    )
    youtube = [{"url": "https://example.test/lyric-hit", "title": "Lyric hit"}]

    original, raw, preliminary, selected = prepare_primary_results(
        youtube,
        [],
        "unmatched lyric fragment",
        {},
        5,
        dependencies,
        allow_unverified=True,
    )

    assert original == youtube
    assert raw == [
        {
            "url": "https://example.test/lyric-hit",
            "title": "Lyric hit",
            "normalized": True,
        }
    ]
    assert preliminary == raw
    assert selected == raw



def test_prepare_primary_results_deduplicates_near_identical_same_source_tracks():
    dependencies = SimpleNamespace(
        normalise_provider_track_identity=lambda item: dict(item),
        rank_music_results=lambda items, query, expected: items,
        candidate_title_matches=lambda item, expected: True,
        candidate_has_explicit_artist_mismatch=lambda item, artist: False,
        candidate_artist_in_title=lambda artist, title: False,
        normalize_match_text=lambda value: " ".join(
            str(value or "").casefold().split()
        ),
    )
    youtube = [
        {
            "url": "https://youtube.com/watch?v=one",
            "source": "YouTube",
            "artist": "Artist",
            "title": "Song (Official Audio)",
            "duration": 180,
        },
        {
            "url": "https://youtube.com/watch?v=two",
            "source": "YouTube",
            "artist": " ARTIST ",
            "title": "Song [Lyrics]",
            "duration": 190,
        },
        {
            "url": "https://youtube.com/watch?v=three",
            "source": "YouTube",
            "artist": "Artist",
            "title": "Song (Extended)",
            "duration": 194,
        },
    ]

    _original, _raw, preliminary, selected = prepare_primary_results(
        youtube, [], "Artist Song", None, 5, dependencies
    )

    assert [item["url"] for item in preliminary] == [
        "https://youtube.com/watch?v=one",
        "https://youtube.com/watch?v=three",
    ]
    assert selected == preliminary



def test_prepare_primary_results_prioritizes_two_soundcloud_then_three_youtube():
    dependencies = SimpleNamespace(
        normalise_provider_track_identity=lambda item: dict(item),
        rank_music_results=lambda items, query, expected: items,
        candidate_title_matches=lambda item, expected: True,
        candidate_has_explicit_artist_mismatch=lambda item, artist: False,
        candidate_artist_in_title=lambda artist, title: False,
        normalize_match_text=lambda value: str(value or "").casefold(),
    )
    youtube = [
        {
            "url": f"https://youtube.com/watch?v={index}",
            "source": "YouTube",
            "artist": f"YT Artist {index}",
            "title": f"YT Song {index}",
        }
        for index in range(5)
    ]
    soundcloud = [
        {
            "url": f"https://soundcloud.com/artist/{index}",
            "source": "SoundCloud",
            "artist": f"SC Artist {index}",
            "title": f"SC Song {index}",
        }
        for index in range(4)
    ]

    _original, _raw, _preliminary, selected = prepare_primary_results(
        youtube, soundcloud, "query", None, 5, dependencies
    )

    assert [item["source"] for item in selected] == [
        "SoundCloud",
        "SoundCloud",
        "YouTube",
        "YouTube",
        "YouTube",
    ]
