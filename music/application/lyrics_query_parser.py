"""User query parsing for the lyrics lookup workflow."""

from __future__ import annotations

import json
import re
import threading
from collections.abc import Callable
from typing import Any

from music.domain.identity import parse_provider_track_title
from music.domain.models.search_deadline import SearchDeadline


def parse_song_query(
    client,
    query: str,
    *,
    cancel_event: threading.Event | None = None,
    deadline: SearchDeadline | None = None,
    classifier_model: str,
    completion: Callable[..., Any],
    logger,
) -> dict[str, str | None]:
    """Split a user query into an explicit track, artist, or lyric fragment."""
    fallback = {
        "track_name": None,
        "artist_name": None,
        "lyric_fragment": None,
    }
    raw = " ".join((query or "").split())

    def explicit_artist_track() -> dict[str, str | None] | None:
        artist_name, track_name = parse_provider_track_title(raw)
        if not artist_name or not track_name:
            return None
        return {
            "track_name": track_name,
            "artist_name": artist_name,
            "lyric_fragment": None,
        }

    def fallback_terms() -> dict[str, str | None]:
        explicit = explicit_artist_track()
        if explicit is not None:
            return explicit

        terms = dict(fallback)
        raw_words = raw.split()
        if len(raw_words) >= 5:
            terms["lyric_fragment"] = raw
        elif raw:
            # Короткие запросы чаще являются названием/исполнителем;
            # LRCLIB и Genius могут искать исходную строку целиком.
            terms["track_name"] = raw
        return terms

    if not raw:
        return fallback
    if cancel_event is not None and cancel_event.is_set():
        return fallback_terms()

    # Пробелы вокруг дефиса или тире однозначно задают
    # разделитель «исполнитель — название»; не расходуем запрос Groq на дополнительное определение.
    explicit = explicit_artist_track()
    if explicit is not None:
        return explicit

    if not client:
        return fallback_terms()

    raw_words = raw.split()
    conversational_markers = re.compile(
        r"(?i)\b(?:по[её]т|по[её]тся|строчк\w*|текст\w*|"
        r"(?:найти|найди|ищу|ищем|подскажи|скинь|вспомни)\s+"
        r"(?:мне\s+)?песн\w*|песн\w*\s+(?:где|со\s+словами))\b"
    )
    # Короткие artist/title запросы сразу идут в LRCLIB/Genius.
    if len(raw_words) < 5 and not conversational_markers.search(raw):
        return fallback_terms()

    if cancel_event is not None and cancel_event.is_set():
        return fallback_terms()

    timeout = 8.0
    if deadline is not None:
        timeout = min(timeout, deadline.remaining_seconds())
        if timeout <= 0:
            return fallback_terms()

    try:
        response = completion(
            client,
            usage_type="music_classifier",
            model=classifier_model,
            messages=[
                {
                    "role": "system",
                    "content": (
                        "Разбери запрос пользователя для поиска одной песни. "
                        "Извлеки только явно названные название песни, исполнителя "
                        "и фрагмент текста песни. Пользователь может указать любые "
                        "из этих полей в любой комбинации. Не додумывай отсутствующие "
                        "данные и не превращай слова из текста песни в название или "
                        "исполнителя. Верни строго JSON с ключами track_name, "
                        "artist_name, lyric_fragment; неизвестные поля — null. "
                        "Сохраняй исходное написание, не добавляй пояснений."
                    ),
                },
                {"role": "user", "content": raw},
            ],
            temperature=0,
            max_completion_tokens=120,
            reasoning_effort="low",
            timeout=timeout,
        )
        content = (response.choices[0].message.content or "").strip()
        if content.startswith("```"):
            content = content.split("\n", 1)[-1].strip()
        if content.lower().startswith("json"):
            content = content[4:].strip()
        content = content.rstrip("`").strip()
        parsed = json.loads(content)
        if not isinstance(parsed, dict):
            return fallback_terms()

        result = {}
        for key in fallback:
            value = parsed.get(key)
            result[key] = (
                " ".join(value.split())
                if isinstance(value, str) and value.strip()
                else None
            )

        if any(result.values()):
            return result

        # Корректный JSON с тремя пустыми полями не даёт полезной
        # классификации. Сохраняем эвристический резервный вариант, используемый при
        # недоступности Groq: длинный ввод считаем фрагментом песни, короткий —
        # скорее запросом по названию или исполнителю. Так find_lyrics_record
        # использует тот же сценарий поиска кандидатов Genius, что и музыкальный поиск.
        return fallback_terms()
    except Exception:
        logger.debug(
            "Не удалось разобрать поля музыкального запроса; использую исходную фразу.",
            exc_info=True,
        )
        return fallback_terms()


def extract_lyric_queries(
    raw_query: str,
    *,
    client,
    deadline: SearchDeadline | None,
    classifier_model: str,
    completion: Callable[..., Any],
    logger,
) -> list[str]:
    """Extract likely lyric fragments while preserving the user's raw phrase as fallback."""
    from music.domain.lyrics_matching import _normalise

    fallback = re.sub(r"[^\w\s]", " ", raw_query or "", flags=re.UNICODE)
    fallback = " ".join(fallback.split())
    if not client or not fallback:
        return [fallback] if fallback else []

    normalized = _normalise(raw_query)
    is_artist_hint = bool(re.fullmatch(r"(?:нет )?.+ поет", normalized))
    conversational_markers = (
        "найди",
        "скинь",
        "спой",
        "пожалуйста",
        "короче",
        "что то такое",
        "чета такое",
        "я помню",
        "песня",
        "трек",
    )
    needs_cleanup = len(fallback.split()) > 8 or any(
        marker in normalized for marker in conversational_markers
    )
    if is_artist_hint or not needs_cleanup:
        logger.debug("Lyrics query planner skipped for an already concise clue.")
        return [fallback]

    planner_timeout = 10.0
    if deadline is not None:
        planner_timeout = min(planner_timeout, deadline.remaining_seconds())
        if planner_timeout <= 0:
            return [fallback]

    try:
        response = completion(
            client,
            usage_type="music_classifier",
            model=classifier_model,
            messages=[
                {
                    "role": "system",
                    "content": (
                        "Ты подготавливаешь запрос для поиска песни по словам, "
                        "которые человек приблизительно вспомнил или надиктовал. "
                        "Извлеки из сообщения только наиболее информативные фрагменты "
                        "предполагаемого текста песни. Самостоятельно отличай слова "
                        "песни от разговорной воды, вводных слов, просьб и комментариев. "
                        "Не используй фиксированный список стоп-слов: решай по контексту. "
                        "Сохраняй реальные слова пользователя и их порядок; можно "
                        "исправить очевидную опечатку или ошибку распознавания речи, "
                        "но нельзя сочинять новые слова, строки, название или исполнителя. "
                        "Верни от 1 до 3 разных поисковых фрагментов, каждый с новой строки, "
                        "без нумерации и пояснений. Первый — самый точный и полезный. "
                        "Если текст песни невозможно выделить, верни исходную фразу."
                    ),
                },
                {
                    "role": "user",
                    "content": f"Сообщение пользователя:\n{raw_query}",
                },
            ],
            temperature=0.1,
            max_completion_tokens=160,
            reasoning_effort="low",
            timeout=planner_timeout,
        )
        raw_result = response.choices[0].message.content or ""
        queries = []
        for line in raw_result.splitlines():
            cleaned = re.sub(
                r"[^\w\s]",
                " ",
                line.strip().lstrip("-•0123456789. )"),
                flags=re.UNICODE,
            )
            cleaned = " ".join(cleaned.split())
            if len(cleaned.split()) >= 3 and cleaned not in queries:
                queries.append(cleaned)
        return queries[:3] or [fallback]
    except Exception:
        logger.warning(
            "Не удалось подготовить поисковые фрагменты через ИИ; использую исходный текст.",
            exc_info=True,
        )
        return [fallback]
