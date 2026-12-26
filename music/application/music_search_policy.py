"""Pure application policies for music refinement and candidate fallback."""

from __future__ import annotations

import re
from collections.abc import Callable

from music.domain.metadata_sanitizer import (
    apply_sanitized_metadata,
    sanitize_track_metadata,
)
from music.domain.models.search_deadline import SearchDeadline


SOUNDCLOUD_PROVIDER_TIMEOUT_SECONDS = 7.0


def provider_search_deadline(
    provider: str,
    stage_deadline: SearchDeadline,
) -> SearchDeadline:
    """Bound one SoundCloud query without consuming the remaining search wave."""
    if provider.strip().casefold() == "soundcloud":
        return stage_deadline.child(SOUNDCLOUD_PROVIDER_TIMEOUT_SECONDS)
    return stage_deadline


def filter_catalog_degraded_single_word_candidates(
    candidates: list[dict],
    query: str,
    *,
    normalize: Callable[[object], str],
    max_results: int,
) -> list[dict]:
    """Keep one-word title/artist hits as explicitly uncertain lexical matches."""
    normalized_query = normalize(query)
    query_tokens = normalized_query.split()
    if len(query_tokens) != 1 or max_results < 1:
        return []

    token = query_tokens[0]
    selected: list[dict] = []
    seen: set[tuple[str, str, str]] = set()
    for raw_candidate in candidates:
        if not isinstance(raw_candidate, dict):
            continue
        candidate = apply_sanitized_metadata(raw_candidate)
        title = normalize(
            candidate.get("canonical_title") or candidate.get("title")
        )
        artist = normalize(
            candidate.get("canonical_artist") or candidate.get("artist")
        )
        if token not in set(title.split()) | set(artist.split()):
            continue
        version_type = str(
            candidate.get("version_type") or "original_or_unspecified"
        ).casefold()
        identity = (artist, title, version_type)
        if identity in seen:
            continue
        seen.add(identity)
        if (
            candidate.get("_catalog_confirmed") is not True
            and candidate.get("_lrclib_verified") is not True
            and str(candidate.get("identity_status") or "").casefold()
            != "confirmed"
        ):
            candidate["identity_status"] = "uncertain"
            candidate["match_confidence"] = "medium"
            candidate["identity_reason"] = "single_word_soft_match"
        selected.append(candidate)
        if len(selected) >= max_results:
            break
    return selected


def _build_music_variant_query(
    clues: list[str],
    candidates: list[dict],
    variant: str,
) -> str:
    """Prefer canonical resolved track metadata over a lyric fragment for versions."""
    if candidates:
        candidate = candidates[0]
        artist = str(
            candidate.get("canonical_artist")
            or candidate.get("display_artist")
            or candidate.get("artist")
            or ""
        ).strip()
        raw_title = str(
            candidate.get("canonical_title")
            or candidate.get("display_title")
            or candidate.get("title")
            or ""
        ).strip()
        base_title = (
            sanitize_track_metadata(
                raw_title,
                artist or None,
                preserve_parsed_artist=False,
            ).canonical_title
            or raw_title
        )
        identity = f"{artist} {base_title}".strip()
        return f"{identity} {variant}".strip()
    return f"{clues[-1]} {variant}".strip() if clues else variant


def _query_matches_candidate_identity(query: str, candidate: dict) -> bool:
    """Allow raw-query fallback only when it names the resolved song."""
    ignored = {
        "найди",
        "найти",
        "песня",
        "песню",
        "песни",
        "трек",
        "треки",
        "музыка",
        "музыку",
        "скачай",
        "скинь",
        "кинь",
        "мне",
        "это",
        "там",
        "еще",
        "ещё",
        "поет",
        "поёт",
        "исполнитель",
    }

    def tokens(value: object) -> set[str]:
        """Normalize one query or candidate into significant policy tokens."""
        normalized = str(value or "").casefold().replace("ё", "е")
        normalized = re.sub(r"[^\w\s]", " ", normalized, flags=re.UNICODE)
        return {
            token
            for token in normalized.split()
            if len(token) > 1 and token not in ignored
        }

    query_tokens = tokens(query)
    identity_tokens = tokens(
        f"{candidate.get('artist') or ''} {candidate.get('title') or ''}"
    )
    if len(query_tokens) < 2 or not identity_tokens:
        return False
    overlap = len(query_tokens & identity_tokens) / len(query_tokens)
    return overlap >= 0.8


def _is_noisy_lyric_candidate(candidate: dict) -> bool:
    """Identify a weak lyric verification score that warrants direct audio fallback."""
    score = candidate.get("_match_score")
    if score is None:
        return False
    try:
        return float(score) < 0.80
    except (TypeError, ValueError):
        return True


def _is_explicit_music_rejection(value: str) -> bool:
    """Accept only unambiguous rejection phrases after a result was delivered."""
    normalized = " ".join(re.sub(r"[^\w\s]", " ", str(value or "").casefold()).split())
    return normalized in {
        "не та песня",
        "другая песня",
        "другую песню",
        "не то",
        "не тот трек",
        "другой трек",
    }


def _looks_like_non_music_request(value: str) -> bool:
    """Recognize explicit non-music intents while a clue window is open."""
    normalized = " ".join(
        re.sub(r"[^\w\s]", " ", str(value or "").casefold().replace("ё", "е")).split()
    )
    if not normalized:
        return False
    exact_single_or_short = {
        "привет",
        "здравствуй",
        "здравствуйте",
        "доброе утро",
        "добрый день",
        "добрый вечер",
        "спасибо",
        "благодарю",
        "пока",
        "погода",
        "помощь",
        "анекдот",
        "новости",
        "меню",
        "hello",
        "hi",
        "thanks",
        "thank you",
        "bye",
        "help",
    }
    if normalized in exact_single_or_short:
        return True
    command_prefixes = (
        "расскажи ",
        "пошути",
        "объясни ",
        "переведи ",
        "реши ",
        "посчитай ",
        "напиши ",
        "составь ",
        "сделай ",
        "сгенерируй ",
        "придумай ",
        "подскажи ",
        "посоветуй ",
        "сравни ",
        "рассчитай ",
        "как написать ",
        "как сделать ",
        "помоги ",
        "почему ",
        "зачем ",
    )
    markers = (
        "анекдот",
        "погода",
        "курс валют",
        "курс доллара",
        "курс евро",
        "биткоин",
        "акции",
        "цена ",
        "стоимость ",
        "рецепт",
        "как приготовить",
        "где купить",
        "перевод",
        "реши задачу",
        "что такое",
        "кто такой",
        "помоги мне",
        "новости",
        "сколько времени",
        "который час",
        "как дела",
        "привет",
        "здравствуй",
        "доброе утро",
        "спасибо",
        "возможности",
        "очисти историю",
    )
    return normalized.startswith(command_prefixes) or any(
        re.search(rf"(?<!\w){re.escape(marker)}(?!\w)", normalized)
        for marker in markers
    )
