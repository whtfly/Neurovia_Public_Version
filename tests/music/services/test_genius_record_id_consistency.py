import os

os.environ.setdefault("TELEGRAM_TOKEN", "test-telegram-token")
os.environ.setdefault("GROQ_API_KEY", "test-groq-key")

import hashlib

from music.domain.identity import _genius_lyrics_record_id
from music.domain.text_normalization import normalize_text
from music.application import lyrics_candidate_lookup as candidate_lookup, lyrics_record_lookup as record_lookup


def test_genius_record_id_uses_real_nul_delimiters():
    artist = "Исполнитель"
    title = "Название"
    url = "https://genius.com/example"
    normalized = f"{normalize_text(artist)}\0{normalize_text(title)}\0{url}"
    expected = "g" + hashlib.sha256(normalized.encode("utf-8")).hexdigest()[:20]

    literal_backslash_zero = (
        f"{normalize_text(artist)}\\0{normalize_text(title)}\\0{url}"
    )
    old_id = (
        "g" + hashlib.sha256(literal_backslash_zero.encode("utf-8")).hexdigest()[:20]
    )

    assert _genius_lyrics_record_id(artist, title, url) == expected
    assert expected != old_id


def test_genius_lookup_paths_share_the_domain_record_id_helper():
    assert record_lookup._genius_lyrics_record_id is _genius_lyrics_record_id
    assert candidate_lookup._genius_lyrics_record_id is _genius_lyrics_record_id
