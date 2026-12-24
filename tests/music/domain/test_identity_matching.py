from music.domain.identity import parse_provider_track_title
from music.domain.identity_matching import evaluate_candidate_identity


def test_short_one_character_title_is_a_valid_exact_identity():
    verdict = evaluate_candidate_identity(
        {"title": "Я", "artist": "Исполнитель", "artist_verified": True},
        {"title": "Я", "artist": "Исполнитель"},
    )
    assert verdict == {"status": "confirmed", "reason": "artist_match"}


def test_short_title_does_not_match_an_unrelated_one_character_title():
    verdict = evaluate_candidate_identity(
        {"title": "U", "artist": "Исполнитель", "artist_verified": True},
        {"title": "Я", "artist": "Исполнитель"},
    )
    assert verdict == {"status": "rejected", "reason": "title_mismatch"}


def test_phonetic_english_spelling_matches_cyrillic_artist_and_title():
    verdict = evaluate_candidate_identity(
        {
            "title": "poshlaya molli",
            "artist": "poshlaya molli",
            "artist_verified": True,
        },
        {"title": "Пошлая Молли", "artist": "Пошлая Молли"},
    )
    assert verdict == {"status": "confirmed", "reason": "artist_match"}


def test_extracted_metadata_can_be_complete_without_verified_artist():
    verdict = evaluate_candidate_identity(
        {
            "title": "Blue River",
            "artist": "Uploader-derived name",
            "artist_verified": False,
            "is_flat": False,
            "channel": "Unrelated Channel",
        },
        {"title": "Blue River", "artist": "Requested Artist"},
    )
    assert verdict == {"status": "uncertain", "reason": "artist_metadata_missing"}


def test_explicit_artist_metadata_still_rejects_conflicting_artist():
    verdict = evaluate_candidate_identity(
        {"title": "Blue River", "artist": "Wrong Artist", "artist_verified": True},
        {"title": "Blue River", "artist": "Requested Artist"},
    )
    assert verdict == {"status": "rejected", "reason": "artist_mismatch"}


def test_soundcloud_quoted_title_is_split_without_losing_version_markers():
    artist, title = parse_provider_track_title("Mimimamumu мимимамуму „Трек (Live)“")
    assert artist == "Mimimamumu мимимамуму"
    assert title == "Трек (Live)"


def test_soundcloud_separator_is_split_but_ambiguous_title_is_preserved():
    artist, title = parse_provider_track_title(
        "Artist Name — Track Name (Slowed + Reverb)"
    )
    assert artist == "Artist Name"
    assert title == "Track Name (Slowed + Reverb)"

    artist, title = parse_provider_track_title("Track Name Remix")
    assert artist is None
    assert title == "Track Name Remix"



def test_parse_explicit_artist_title_accepts_only_short_delimited_queries():
    from music.domain.identity import parse_explicit_artist_title

    assert parse_explicit_artist_title("Artist — Song") == ("Artist", "Song")
    assert parse_explicit_artist_title("Artist - Song") == ("Artist", "Song")
    assert parse_explicit_artist_title("Artist Song") is None
    assert parse_explicit_artist_title("Artist — One Two Three Four Five Six Seven") is None
