"""Pure application policies for music refinement and candidate fallback."""

from __future__ import annotations

import re


def _build_music_variant_query(
    clues: list[str],
    candidates: list[dict],
    variant: str,
) -> str:
    """Prefer resolved track metadata over a lyric fragment for version searches."""
    if candidates:
        candidate = candidates[0]
        identity = f"{candidate.get('artist') or ''} {candidate.get('title') or ''}"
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
    normalized = " ".join(re.sub(r"[^\w\s]", " ", str(value or "").casefold()).split())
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
        "пока",
        "hello",
        "hi",
        "возможности",
        "очисти историю",
    )
    return normalized.startswith(command_prefixes) or any(
        marker in normalized for marker in markers
    )
