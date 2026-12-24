import pytest

from music.domain.text_normalization import (
    normalize_match_text,
    normalize_text,
    transliterate_phonetic_ru_en,
    transliterate_words,
)


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("f**k", "fuck"),
        ("бл*ть", "блять"),
        ("Пошлая Молли!", "пошлая молли"),
        ("Radiohead (Live)", "radiohead live"),
        ("ЁЖИК (В ТУМАНЕ)!", "ежик в тумане"),
        ("Hello, WORLD!!!", "hello world"),
        ("  Artist   —   Song  ", "artist song"),
        ("Группа [альбом] (версия)", "группа альбом версия"),
    ],
)
def test_base_normalization_remains_stable(raw, expected):
    assert normalize_match_text(raw) == expected
    assert normalize_text(raw) == expected


def test_phonetic_transliteration_recovers_russian_artist_names():
    assert transliterate_phonetic_ru_en("poshlaya molli") == "пошлая молли"
    assert transliterate_words("пошлая молли") == "poshlaya molli"


def test_transliterate_words_preserves_short_tokens_by_default():
    assert transliterate_words("Привет мир") == "privet mir"
    assert transliterate_words("Я и ты") == "я и ты"
    assert transliterate_words("Я и ты", min_token_length=2) == "я и ty"


@pytest.mark.parametrize(
    ("source", "expected"),
    [
        ("privet mir", "привет мир"),
        ("shchuka", "щука"),
        ("zhizn", "жизн"),
        ("hello world", "хелло ворлд"),
    ],
)
def test_phonetic_transliteration_converts_latin_phonetics(source, expected):
    assert transliterate_phonetic_ru_en(source) == expected


def test_phonetic_transliteration_keeps_existing_cyrillic_words():
    assert transliterate_phonetic_ru_en("привет мир") == "привет мир"


def test_one_character_titles_and_yo_normalization_survive():
    assert normalize_match_text("Я") == "я"
    assert normalize_match_text("U") == "u"
    assert normalize_match_text("Ёж") == "еж"
