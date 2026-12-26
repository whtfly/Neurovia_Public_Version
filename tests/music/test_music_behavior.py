"""Fast behavior checks for the public music-search domain contracts."""

import pytest

from music.application.search_intent import (
    detect_music_variant,
    is_gibberish_or_spam_input,
    is_keyboard_spam_input,
    is_music_refinement,
)
from music.domain.direct_music_url import (
    is_direct_music_playlist_url,
    parse_direct_music_url,
)
from music.domain.metadata_sanitizer import (
    parse_duration_seconds,
    sanitize_track_metadata,
)


@pytest.mark.parametrize("value", ["", "   ", "\t\n"])
def test_empty_music_clues_are_rejected(value):
    assert is_gibberish_or_spam_input(value)


@pytest.mark.parametrize("value", ["⠀", "⠀⠀⠀"])
def test_braille_blank_music_clues_are_rejected(value):
    assert is_gibberish_or_spam_input(value)


@pytest.mark.parametrize("value", ["!!!", "♫♪♬", "— …"])
def test_non_alphanumeric_music_clues_are_rejected(value):
    assert is_gibberish_or_spam_input(value)


def test_keyboard_mash_is_classified_for_direct_audio_path():
    assert is_keyboard_spam_input("фывапролдж")


def test_real_track_query_is_not_keyboard_spam():
    assert not is_keyboard_spam_input("Pink Pantheress Break It Off")


@pytest.mark.parametrize(
    ("query", "expected"),
    [
        ("artist спид ап", "speed up"),
        ("artist slowed", "slowed"),
        ("artist remix", "remix"),
        ("artist минус", "instrumental"),
    ],
)
def test_primary_queries_recognize_recording_modifiers(query, expected):
    assert detect_music_variant(query) == expected


@pytest.mark.parametrize(
    ("clue", "expected"),
    [
        ("это спид ап", "speed up"),
        ("это slowed", "slowed"),
        ("это remix", "remix"),
        ("это минус", "instrumental"),
    ],
)
def test_refinement_clues_recognize_recording_modifiers(clue, expected):
    assert detect_music_variant(clue) == expected


def test_music_refinement_detects_additional_lyric_clue():
    assert is_music_refinement("там ещё поётся про лето")


@pytest.mark.parametrize(
    ("provider_title", "expected_title"),
    [
        ("Artist - Track (Bonus)", "Track"),
        ("Artist - Track (Official Video)", "Track"),
        ("Artist - Track [Lyrics]", "Track"),
    ],
)
def test_metadata_sanitizer_removes_upload_annotations(provider_title, expected_title):
    metadata = sanitize_track_metadata(provider_title)
    assert metadata.canonical_title == expected_title


def test_metadata_sanitizer_deduplicates_explicit_artist_credit():
    metadata = sanitize_track_metadata(
        "Pink Pantheress - Break It Off",
        artist="Pink Pantheress",
    )
    assert metadata.canonical_title == "Break It Off"
    assert metadata.canonical_artist == "Pink Pantheress"


def test_metadata_sanitizer_preserves_speed_up_version():
    metadata = sanitize_track_metadata("Artist - Track (Speed Up)")
    assert metadata.canonical_title == "Track"
    assert metadata.version_type == "speed_up"
    assert metadata.display_title == "Track (Speed Up)"


def test_metadata_sanitizer_preserves_remix_version():
    metadata = sanitize_track_metadata("Artist - Track (Remix)")
    assert metadata.canonical_title == "Track"
    assert metadata.version_type == "remix"
    assert metadata.display_title == "Track (Remix)"


def test_metadata_sanitizer_preserves_hyphenated_track_title():
    metadata = sanitize_track_metadata("Self-Control")
    assert metadata.canonical_title == "Self-Control"


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        (900, 900.0),
        ("15:00", 900.0),
        ("900", 900.0),
    ],
)
def test_duration_limit_includes_exactly_fifteen_minutes(value, expected):
    assert parse_duration_seconds(value) == expected


@pytest.mark.parametrize("value", [901, "15:01", "901"])
def test_duration_over_fifteen_minutes_is_detectable(value):
    duration = parse_duration_seconds(value)
    assert duration is not None
    assert duration > 900


def test_duration_parser_rejects_invalid_and_non_finite_values():
    assert parse_duration_seconds(True) is None
    assert parse_duration_seconds("not-a-duration") is None
    assert parse_duration_seconds(float("inf")) is None


@pytest.mark.parametrize(
    ("url", "provider"),
    [
        ("https://youtu.be/dQw4w9WgXcQ", "YouTube"),
        ("https://www.youtube.com/watch?v=dQw4w9WgXcQ", "YouTube"),
        ("https://soundcloud.com/artist/track", "SoundCloud"),
    ],
)
def test_supported_direct_track_links_are_recognized(url, provider):
    assert parse_direct_music_url(url) == (url, provider)


def test_unsupported_direct_link_is_not_recognized():
    assert parse_direct_music_url("https://example.com/track") is None


def test_youtube_playlist_link_is_classified_as_playlist():
    assert is_direct_music_playlist_url(
        "https://www.youtube.com/playlist?list=PL123",
        "YouTube",
    )


def test_single_youtube_video_with_playlist_context_is_not_playlist_only():
    assert not is_direct_music_playlist_url(
        "https://www.youtube.com/watch?v=video123&list=PL123",
        "YouTube",
    )


def test_soundcloud_set_link_is_classified_as_playlist():
    assert is_direct_music_playlist_url(
        "https://soundcloud.com/artist/sets/favorites",
        "SoundCloud",
    )
