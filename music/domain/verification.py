"""Pure lyric cleanup and ordered phrase verification."""

from __future__ import annotations

import html
import re
from dataclasses import dataclass
from difflib import SequenceMatcher

from music.domain.text_normalization import (
    normalize_match_text,
    transliterate_phonetic_ru_en,
    transliterate_words,
)


@dataclass(frozen=True)
class LyricVerificationResult:
    """Deterministic evidence for one remembered lyric fragment."""

    score: float
    matched: bool
    matched_words: int
    total_words: int
    window: tuple[int, int] | None = None


_NOISE_LINES = (
    re.compile(r"^\d+\s*contributors?(?:translations?)?(?:\s+.*)?$", re.IGNORECASE),
    re.compile(r"^\d+\s*embed$", re.IGNORECASE),
    re.compile(
        r"^(?:you might also like|embed|share|translations?|lyrics)$", re.IGNORECASE
    ),
    re.compile(r"^(?:read more|see more|show more)$", re.IGNORECASE),
)


def clean_genius_lyrics(value: object) -> str:
    """Remove Genius page chrome and markup while retaining lyric line order."""
    text = html.unescape(str(value or ""))
    text = re.sub(r"<[^>]*>", " ", text)
    text = text.replace("\u200b", "").replace("\ufeff", "")
    cleaned: list[str] = []
    for raw_line in text.splitlines():
        line = re.sub(r"\s+", " ", raw_line).strip()
        if line.casefold() == "you might also like":
            break
        if not line or any(pattern.fullmatch(line) for pattern in _NOISE_LINES):
            continue
        if re.fullmatch(
            r"\[(?:verse|chorus|bridge|intro|outro|pre[- ]chorus|post[- ]chorus|hook|refrain)(?:\s+\d+)?\]",
            line,
            flags=re.IGNORECASE,
        ):
            continue
        cleaned.append(line)
    return "\n".join(cleaned).strip()


def _word_forms(value: str) -> tuple[str, ...]:
    normalized = normalize_match_text(value)
    forms = {
        normalized,
        transliterate_words(normalized, min_token_length=3),
        transliterate_phonetic_ru_en(normalized),
    }
    return tuple(form for form in forms if form)


def _word_similarity(expected: str, actual: str) -> float:
    expected_forms = _word_forms(expected)
    actual_forms = _word_forms(actual)
    if not expected_forms or not actual_forms:
        return 0.0
    best = 0.0
    for left in expected_forms:
        for right in actual_forms:
            if left == right:
                return 1.0
            if min(len(left), len(right)) <= 2:
                continue
            best = max(best, SequenceMatcher(None, left, right).ratio())
    phonetic_expected = transliterate_phonetic_ru_en(expected)
    phonetic_actual = transliterate_phonetic_ru_en(actual)
    if phonetic_expected and phonetic_actual:
        phonetic_score = SequenceMatcher(
            None, phonetic_expected, phonetic_actual
        ).ratio()
        best = max(best, min(1.0, phonetic_score * 1.08))
    return best


def verify_lyric_fragment(
    fragment: object,
    lyrics: object,
) -> LyricVerificationResult:
    """Verify a phrase in order inside a bounded lyric window, never as a word bag."""
    query_words = normalize_match_text(fragment).split()
    lyric_words = normalize_match_text(clean_genius_lyrics(lyrics)).split()
    if not query_words or not lyric_words:
        return LyricVerificationResult(0.0, False, 0, len(query_words))

    if len(query_words) == 1:
        best_index, best = max(
            enumerate(_word_similarity(query_words[0], word) for word in lyric_words),
            key=lambda item: item[1],
            default=(-1, 0.0),
        )
        matched = best >= (0.95 if len(query_words[0]) <= 2 else 0.90)
        window = (best_index, best_index) if matched and best_index >= 0 else None
        return LyricVerificationResult(best, matched, int(matched), 1, window)

    best_score = 0.0
    best_window: tuple[int, int] | None = None
    best_count = 0
    max_span = len(query_words) + max(2, len(query_words) // 2)
    for start in range(len(lyric_words)):
        cursor = start
        matched_count = 0
        matched_similarity = 0.0
        skipped_query_word = False
        last_match = start - 1
        window_width = 1 if len(query_words) <= 3 else 2
        for expected in query_words:
            best_index = -1
            best_similarity = 0.0
            for index in range(cursor, min(len(lyric_words), cursor + window_width)):
                similarity = _word_similarity(expected, lyric_words[index])
                threshold = (
                    0.75 if min(len(expected), len(lyric_words[index])) >= 5 else 0.82
                )
                if similarity >= threshold and similarity > best_similarity:
                    best_index = index
                    best_similarity = similarity
            if best_index < 0:
                if len(query_words) >= 4 and not skipped_query_word:
                    skipped_query_word = True
                    continue
                break
            if best_index - start >= max_span:
                break
            matched_count += 1
            matched_similarity += best_similarity
            last_match = best_index
            cursor = best_index + 1
        score = matched_similarity / len(query_words)
        if score > best_score:
            best_score = score
            best_count = matched_count
            best_window = (start, last_match) if last_match >= start else None

    matched = best_count >= 2 and best_score >= 0.80 and best_window is not None
    return LyricVerificationResult(
        score=min(1.0, best_score),
        matched=matched,
        matched_words=best_count,
        total_words=len(query_words),
        window=best_window,
    )
