from music.application.candidate_identity import (
    CandidateIdentityDependencies,
    CandidateIdentityMatcher,
)


def _matcher():
    return CandidateIdentityMatcher(
        CandidateIdentityDependencies(
            assess_music_candidate=lambda track, expected: {
                "artist_match_score": (
                    1.0
                    if str(track.get("artist") or "").casefold()
                    == str(expected.get("artist") or "").casefold()
                    else 0.0
                )
            },
            clean_provider_query_part=lambda value: str(value or "").strip(),
            normalize_match_text=lambda value: " ".join(
                str(value or "").casefold().replace("ё", "е").split()
            ),
            transliterate_words=lambda value: value,
        )
    )


def test_identity_matcher_keeps_matching_artist_and_title():
    matcher = _matcher()
    tracks = [
        {
            "artist": "Artist",
            "title": "Artist - Blue River",
            "url": "https://youtube.com/watch?v=match",
        },
        {
            "artist": "Other Artist",
            "title": "Blue River",
            "url": "https://youtube.com/watch?v=wrong-artist",
        },
    ]

    result = matcher.filter_relevant_candidates(
        tracks,
        {"artist": "Artist", "title": "Blue River"},
    )

    assert [item["url"] for item in result] == ["https://youtube.com/watch?v=match"]


def test_identity_matcher_ignores_generic_artist_labels():
    matcher = _matcher()
    track = {
        "artist": "Unknown Artist",
        "title": "Blue River",
        "is_flat": True,
    }

    assert not matcher.candidate_has_explicit_artist_mismatch(track, "Artist")


def test_title_match_does_not_drop_remix_identity():
    matcher = _matcher()

    assert not matcher.candidate_title_matches(
        {"title": "Blue River"},
        {"title": "Blue River (Remix)"},
    )
    assert matcher.candidate_title_matches(
        {"title": "Blue River (Remix)"},
        {"title": "Blue River (Remix)"},
    )


def test_title_match_does_not_treat_parenthetical_text_as_a_title():
    matcher = _matcher()

    assert not matcher.candidate_title_matches(
        {"title": "Remix"},
        {"title": "Blue River (Remix)"},
    )

    assert not matcher.candidate_title_matches(
        {"title": "Castles 2"},
        {"title": "Песня (Castles 2)"},
    )


def test_title_match_allows_provider_to_omit_feature_credit():
    matcher = _matcher()

    assert matcher.candidate_title_matches(
        {"title": "Blue River"},
        {"title": "Blue River (feat. Guest Artist)"},
    )


def test_title_match_rejects_version_mismatch_even_for_long_titles():
    matcher = _matcher()

    assert not matcher.candidate_title_matches(
        {"title": "Blue River Across the Ocean"},
        {"title": "Blue River Across the Ocean Remix"},
    )


def test_title_overlap_does_not_reward_a_different_version():
    matcher = _matcher()

    assert (
        matcher.candidate_title_overlap(
            {"title": "Blue River Across the Ocean"},
            {"title": "Blue River Across the Ocean Remix"},
        )
        == 0.0
    )


def test_ordinary_live_word_is_not_treated_as_a_recording_version():
    matcher = _matcher()

    assert matcher.candidate_title_matches(
        {"title": "Live Forever"},
        {"title": "Live Forever"},
    )
    assert not matcher.candidate_title_matches(
        {"title": "Live Forever (Live)"},
        {"title": "Live Forever"},
    )


def test_compound_version_labels_are_detected():
    matcher = _matcher()

    assert not matcher.candidate_title_matches(
        {"title": "Blue River"},
        {"title": "Blue River (A Cappella)"},
    )
    assert not matcher.candidate_title_matches(
        {"title": "Blue River"},
        {"title": "Blue River (Slowed + Reverb)"},
    )


def test_trailing_version_label_is_detected_without_parentheses():
    matcher = _matcher()

    assert not matcher.candidate_title_matches(
        {"title": "Blue River"},
        {"title": "Blue River - Remix"},
    )


def test_equivalent_remix_suffix_formats_share_the_same_version_marker():
    matcher = _matcher()

    assert matcher.candidate_title_matches(
        {"title": "Blue River - Remix"},
        {"title": "Blue River (Remix)"},
    )


def test_different_explicit_versions_remain_incompatible_after_normalization():
    matcher = _matcher()

    assert not matcher.candidate_title_matches(
        {"title": "Blue River - Remix"},
        {"title": "Blue River (Live)"},
    )


def test_title_match_rejects_localized_version_mismatches():
    matcher = _matcher()

    assert not matcher.candidate_title_matches(
        {"title": "Blue River"},
        {"title": "Blue River (Ремикс)"},
    )
    assert not matcher.candidate_title_matches(
        {"title": "Blue River"},
        {"title": "Blue River (Замедленная)"},
    )


def test_title_match_rejects_extra_distinctive_words():
    matcher = _matcher()

    assert not matcher.candidate_title_matches(
        {"title": "Blue River and the Storm"},
        {"title": "Blue River"},
    )


def test_title_match_allows_explicit_artist_prefix():
    matcher = _matcher()

    assert matcher.candidate_title_matches(
        {"title": "Artist - Blue River"},
        {"artist": "Artist", "title": "Blue River"},
    )


def test_identity_accepts_british_spelling_of_favourite():
    from music.domain.identity_matching import evaluate_candidate_identity

    verdict = evaluate_candidate_identity(
        {"title": "Your Favourite Dress", "artist": "Lil Peep"},
        {"title": "Your Favorite Dress", "artist": "Lil Peep"},
    )

    assert verdict == {"status": "confirmed", "reason": "artist_match"}


def test_identity_ignores_provider_lyrics_and_album_annotations():
    from music.domain.identity_matching import evaluate_candidate_identity

    for title in (
        "Your Favorite Dress (Lyrics)",
        "Your Favorite Dress (Castles 2)",
    ):
        verdict = evaluate_candidate_identity(
            {"title": title, "artist": "Lil Peep"},
            {"title": "Your Favorite Dress", "artist": "Lil Peep"},
        )
        assert verdict == {"status": "confirmed", "reason": "artist_match"}


def test_identity_still_rejects_explicit_recording_version_mismatch():
    from music.domain.identity_matching import evaluate_candidate_identity

    verdict = evaluate_candidate_identity(
        {"title": "Your Favorite Dress (Live)", "artist": "Lil Peep"},
        {"title": "Your Favorite Dress", "artist": "Lil Peep"},
    )

    assert verdict == {"status": "rejected", "reason": "title_mismatch"}


def test_title_match_accepts_parenthetical_translated_title():
    matcher = _matcher()

    assert matcher.candidate_title_matches(
        {"title": "I'll Be Your Puppy (Official Audio)"},
        {
            "artist": "Пошлая Молли",
            "title": "Буду твоим пёсиком (I'll Be Your Puppy)",
        },
    )


def test_identity_match_ignores_unbracketed_official_audio_suffix():
    from music.domain.identity_matching import evaluate_candidate_identity

    verdict = evaluate_candidate_identity(
        {"title": "Blue River Official Audio", "artist": "Artist"},
        {"title": "Blue River", "artist": "Artist"},
    )

    assert verdict == {"status": "confirmed", "reason": "artist_match"}



def test_uncertain_direct_result_is_confirmed_by_shared_identity_policy():
    from music.bootstrap.music_service_helpers import normalise_provider_track_identity
    from music.domain.identity_matching import evaluate_candidate_identity

    matcher = CandidateIdentityMatcher(
        CandidateIdentityDependencies(
            assess_music_candidate=lambda _track, _expected: {},
            clean_provider_query_part=lambda value: str(value or "").strip(),
            normalize_match_text=lambda value: " ".join(
                str(value or "").casefold().replace("ё", "е").split()
            ),
            transliterate_words=lambda value: value,
            normalise_provider_track_identity=normalise_provider_track_identity,
            evaluate_candidate_identity=evaluate_candidate_identity,
        )
    )
    item = {
        "title": "Artist - Blue River",
        "url": "https://youtube.com/watch?v=verified",
        "identity_status": "uncertain",
    }

    confirmed = matcher.confirm_uncertain_direct_result(
        item,
        [{"artist": "Artist", "title": "Blue River"}],
    )

    assert confirmed is True
    assert item["identity_status"] == "confirmed"
    assert item["matched_song"] == "Artist — Blue River"
