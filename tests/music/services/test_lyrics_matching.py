from music.domain import lyrics_matching


def test_significant_lyric_words_omit_common_request_words_and_keep_numbers():
    assert lyrics_matching._significant_lyric_words("Найди песню 2026 снова") == [
        "2026",
        "снова",
    ]


def test_lyric_payload_quality_prefers_verified_plain_text_and_synced_payload():
    record = {
        "plainLyrics": "verified words",
        "syncedLyrics": "[00:01] verified words",
    }

    assert lyrics_matching._lyrics_payload_quality(record) == (
        True,
        len("verified words"),
        len("[00:01] verified words"),
    )


def test_genius_metadata_cleaner_removes_editorial_suffixes():
    assert (
        lyrics_matching._clean_genius_metadata(
            "Track Name [Official Video] (feat. Guest) - Official Audio"
        )
        == "Track Name"
    )
