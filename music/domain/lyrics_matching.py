"""Pure lyric matching and Genius metadata normalization helpers."""

from __future__ import annotations

import re
from difflib import SequenceMatcher
from typing import Any

from music.domain.text_normalization import normalize_match_text
from music.domain.verification import verify_lyric_fragment


_LYRIC_IGNORED_WORDS = {
    "это",
    "там",
    "как",
    "что",
    "или",
    "для",
    "мне",
    "меня",
    "тебя",
    "тебе",
    "его",
    "ее",
    "её",
    "она",
    "они",
    "все",
    "всё",
    "мой",
    "моя",
    "мое",
    "моё",
    "твой",
    "твоя",
    "так",
    "еще",
    "ещё",
    "уже",
    "просто",
    "очень",
    "если",
    "когда",
    "песня",
    "песню",
    "трек",
    "скинь",
    "найди",
    "привет",
    "чтобы",
    "чтоб",
    "видеть",
    "который",
    "которая",
    "которые",
}


def _artist_name_similarity(expected: object, actual: object) -> float:
    """Compare artist names, treating spacing and punctuation as insignificant."""
    expected_compact = re.sub(r"[\W_]+", "", str(expected or "").casefold())
    actual_compact = re.sub(r"[\W_]+", "", str(actual or "").casefold())
    if not expected_compact or not actual_compact:
        return 0.0
    if expected_compact == actual_compact:
        return 1.0
    return SequenceMatcher(
        None,
        normalize_match_text(str(expected or "")),
        normalize_match_text(str(actual or "")),
    ).ratio()


def _significant_lyric_words(value: str) -> list[str]:
    """Возвращает нормализованные значимые слова и числа для сопоставления фрагмента текста."""
    return [
        word
        for word in _normalise(value).split()
        if (len(word) > 2 or word.isdigit()) and word not in _LYRIC_IGNORED_WORDS
    ]


def _lyric_match_score(query: str, lyrics: str) -> float:
    """Return ordered-window lyric evidence, not unordered word overlap."""
    return verify_lyric_fragment(query, lyrics).score


def _find_contiguous_lyric_match(
    query_words: list[str],
    lyric_words: list[str],
) -> tuple[int, int] | None:
    """Find a verified ordered phrase window for legacy callers."""
    result = verify_lyric_fragment(" ".join(query_words), " ".join(lyric_words))
    return result.window if result.matched else None


def _normalise(value: str) -> str:
    """Normalize text using the shared music identity rules."""
    return normalize_match_text(value)


def _lyrics_payload_quality(record: dict[str, Any]) -> tuple[int, int, int]:
    """Ranks duplicate records by the amount of usable lyric text they contain."""
    plain = record.get("plainLyrics")
    verified = record.get("_verified_lyrics")
    lyrics = plain if isinstance(plain, str) and plain.strip() else verified
    lyrics = (
        lyrics if isinstance(lyrics, str) and lyrics.strip() else record.get("lyrics")
    )
    lyrics = lyrics.strip() if isinstance(lyrics, str) else ""
    synced = record.get("syncedLyrics")
    synced_length = len(synced.strip()) if isinstance(synced, str) else 0
    return (bool(lyrics), len(lyrics), synced_length)


def _clean_genius_metadata(value: str) -> str:
    """Удаляет служебные пометки Genius перед поиском метаданных в LRCLIB."""
    cleaned = str(value or "").strip()
    # Фрагменты в квадратных скобках обычно являются аннотациями, производственными
    # пометками, тегами релиза или версиями, а не частью канонического названия.
    cleaned = re.sub(r"\s*\[[^\]]*\]", " ", cleaned)
    # Сохраняем значимые части названия в скобках, но удаляем типовые авторские
    # пометки и обозначения релиза/версии, добавленные Genius.
    cleaned = re.sub(
        r"\s*\((?=[^)]*(?:feat(?:uring)?\.?|ft\.?|prod\.?|produced by|"
        r"remix|remaster(?:ed)?|official|version|edit|live|acoustic|instrumental))"
        r"[^)]*\)",
        " ",
        cleaned,
        flags=re.IGNORECASE,
    )
    cleaned = re.sub(
        r"\s*[-|–—]\s*(?:official(?: music)? video|official audio|lyrics video|"
        r"lyrics|prod\.?\s+by\b).*$",
        "",
        cleaned,
        flags=re.IGNORECASE,
    )
    cleaned = re.sub(r"\s+", " ", cleaned).strip(" -|–—")
    return cleaned.strip()
