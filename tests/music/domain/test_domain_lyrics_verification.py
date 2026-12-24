from music.domain.verification import clean_genius_lyrics, verify_lyric_fragment


def test_genius_cleanup_removes_page_chrome_and_preserves_lyric_order():
    lyrics = clean_genius_lyrics(
        "3 ContributorsTranslations\n[Verse 1]\nFirst lyric line\n"
        "Second lyric line\nYou might also like\nEmbed\nRecommendation"
    )
    assert lyrics == "First lyric line\nSecond lyric line"


def test_ordered_lyric_phrase_is_verified_inside_a_small_window():
    result = verify_lyric_fragment(
        "убей меня выкинь тело",
        "здесь убей меня быстро выкинь тело потом",
    )
    assert result.matched
    assert result.score >= 0.80
    assert result.window is not None


def test_dispersed_words_do_not_confirm_a_lyric_candidate():
    result = verify_lyric_fragment(
        "убей меня выкинь тело",
        "убей сегодня город меня потом ветер выкинь за горизонт тело",
    )
    assert not result.matched


def test_short_fragment_requires_exact_word_evidence():
    assert verify_lyric_fragment("U", "U are here").matched
    assert not verify_lyric_fragment("U", "you are here").matched


def test_masked_profanity_matches_its_unmasked_lyric_form():
    assert verify_lyric_fragment("f**k", "fuck the noise").matched
