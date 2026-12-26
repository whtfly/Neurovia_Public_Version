"""User query parsing for the lyrics lookup workflow."""

from __future__ import annotations

import json
import re
import threading
import time
from collections.abc import Callable, Iterable
from typing import Any

from music.domain.identity import _normalise_track_identity, parse_provider_track_title
from music.domain.models.search_deadline import SearchDeadline
from music.domain.text_normalization import normalize_match_text


def parse_song_query(
    client,
    query: str,
    *,
    cancel_event: threading.Event | None = None,
    deadline: SearchDeadline | None = None,
    classifier_model: str,
    completion: Callable[..., Any],
    logger,
    gemini_completion: Callable[..., str] | None = None,
    gemini_models: Iterable[str] = (),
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

    gemini_cascade = tuple(
        dict.fromkeys(
            model.strip()
            for model in tuple(gemini_models)
            if isinstance(model, str) and model.strip()
        )
    )
    has_gemini = callable(gemini_completion) and bool(gemini_cascade)
    if not client and not has_gemini:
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

    operation_started = time.monotonic()
    operation_budget = 4.0
    if deadline is not None:
        operation_budget = min(operation_budget, deadline.remaining_seconds())
    if operation_budget <= 0:
        return fallback_terms()

    system_prompt = (
        "Разбери запрос пользователя для поиска одной песни. "
        "Извлеки только явно названные название песни, исполнителя "
        "и фрагмент текста песни. Пользователь может указать любые "
        "из этих полей в любой комбинации. Не додумывай отсутствующие "
        "данные и не превращай слова из текста песни в название или "
        "исполнителя. Верни строго JSON с ключами track_name, "
        "artist_name, lyric_fragment; неизвестные поля — null. "
        "Сохраняй исходное написание, не добавляй пояснений."
    )

    def parse_content(content: str) -> dict[str, str | None] | None:
        content = str(content or "").strip()
        if content.startswith("```"):
            content = content.split("\n", 1)[-1].strip()
        if content.lower().startswith("json"):
            content = content[4:].strip()
        content = content.rstrip("```").strip()
        parsed = json.loads(content)
        if not isinstance(parsed, dict):
            return None
        result = {}
        for key in fallback:
            value = parsed.get(key)
            result[key] = (
                " ".join(value.split())
                if isinstance(value, str) and value.strip()
                else None
            )
        return result if any(result.values()) else None

    if has_gemini:
        for model in gemini_cascade:
            remaining = operation_budget - (time.monotonic() - operation_started)
            if remaining <= 0 or (
                cancel_event is not None and cancel_event.is_set()
            ):
                break
            try:
                content = gemini_completion(
                    model=model,
                    system_prompt=system_prompt,
                    user_prompt=raw,
                    timeout=remaining,
                    max_output_tokens=120,
                )
                parsed = parse_content(content)
                if parsed is not None:
                    return parsed
            except Exception:
                logger.debug(
                    "Gemini не смог разобрать музыкальный запрос. model=%s",
                    model,
                    exc_info=True,
                )

    remaining = operation_budget - (time.monotonic() - operation_started)
    if client and remaining > 0 and not (
        cancel_event is not None and cancel_event.is_set()
    ):
        try:
            response = completion(
                client,
                usage_type="music_classifier",
                model=classifier_model,
                messages=[
                    {"role": "system", "content": system_prompt},
                    {"role": "user", "content": raw},
                ],
                temperature=0,
                max_completion_tokens=120,
                reasoning_effort="low",
                timeout=min(remaining, 8.0),
            )
            parsed = parse_content(response.choices[0].message.content or "")
            if parsed is not None:
                return parsed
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


def resolve_artist_for_track_title(
    client,
    title: str,
    *,
    query_hint: str = "",
    classifier_model: str,
    fallback_models: Iterable[str] = (),
    completion: Callable[..., Any],
    logger,
    cancel_event: threading.Event | None = None,
    deadline: SearchDeadline | None = None,
    gemini_completion: Callable[..., str] | None = None,
    gemini_models: Iterable[str] = (),
) -> dict[str, str] | None:
    """Resolve a missing artist from an exact track title using a bounded Gemini/Groq cascade."""
    raw_title = " ".join(str(title or "").split())
    gemini_cascade = tuple(
        dict.fromkeys(
            model.strip()
            for model in tuple(gemini_models)
            if isinstance(model, str) and model.strip()
        )
    )
    has_gemini = callable(gemini_completion) and bool(gemini_cascade)
    if not raw_title or (not client and not has_gemini) or (
        cancel_event is not None and cancel_event.is_set()
    ):
        return None

    started_at = time.monotonic()
    budget_seconds = 3.5
    groq_models = (
        tuple(
            dict.fromkeys(
                model.strip()
                for model in (classifier_model, *tuple(fallback_models))
                if isinstance(model, str) and model.strip()
            )
        )
        if client
        else ()
    )
    if not gemini_cascade and not groq_models:
        return None
    models = tuple((model, True) for model in gemini_cascade) + tuple(
        (model, False) for model in groq_models
    )

    context = " ".join(str(query_hint or "").split())[:300]
    system_prompt = (
        "Ты музыкальный метадата-резолвер. По точному названию существующей "
        "песни определи её реального исполнителя. Не угадывай по похожим словам, "
        "не подменяй песню другой записью и не выдумывай исполнителя. Контекст "
        "запроса пользователя можно использовать только как дополнительную подсказку. "
        "Если название неоднозначно, исполнитель неизвестен или уверенность не высокая, "
        'верни пустые поля и confidence="low". Верни строго JSON с полями artist, '
        'title и confidence (high или low). Поле title должно дословно повторять '
        "переданное название песни."
    )
    user_prompt = f"Название трека: {raw_title}"
    if context:
        user_prompt += f"\nКонтекст исходного запроса: {context}"

    for model, use_gemini in models:
        if cancel_event is not None and cancel_event.is_set():
            return None
        remaining = budget_seconds - (time.monotonic() - started_at)
        if deadline is not None:
            remaining = min(remaining, deadline.remaining_seconds())
        if remaining <= 0:
            break
        timeout = min(1.8, remaining)
        try:
            if use_gemini:
                content = str(
                    gemini_completion(
                        model=model,
                        system_prompt=system_prompt,
                        user_prompt=user_prompt,
                        timeout=timeout,
                        max_output_tokens=180,
                    )
                    or ""
                ).strip()
            else:
                response = completion(
                    client,
                    usage_type="music_classifier",
                    model=model,
                    messages=[
                        {"role": "system", "content": system_prompt},
                        {"role": "user", "content": user_prompt},
                    ],
                    temperature=0,
                    max_completion_tokens=180,
                    reasoning_effort="low",
                    timeout=timeout,
                )
                content = str(response.choices[0].message.content or "").strip()
            fence = chr(96) * 3
            if content.startswith(fence):
                content = content.split("\\n", 1)[-1].strip().rstrip(fence).strip()
            if content[:4].casefold() == "json":
                content = content[4:].strip()
            parsed = json.loads(content)
        except Exception as exc:
            logger.warning(
                "[MUSIC][LYRICS][TITLE_ARTIST_MODEL_FAILED] "
                "provider=%s model=%s error_type=%s",
                "gemini" if use_gemini else "groq",
                model,
                type(exc).__name__,
            )
            continue
        if not isinstance(parsed, dict):
            continue
        artist = " ".join(str(parsed.get("artist") or "").split()).strip(" -—:")
        resolved_title = " ".join(
            str(parsed.get("title") or "").split()
        ).strip(" -—:")
        confidence = str(parsed.get("confidence") or "").strip().casefold()
        if (
            artist
            and resolved_title
            and normalize_match_text(resolved_title)
            == normalize_match_text(raw_title)
            and confidence in {"high", "высокая"}
        ):
            logger.info(
                "[MUSIC][LYRICS][TITLE_ARTIST_RESOLVED] provider=%s model=%s",
                "gemini" if use_gemini else "groq",
                model,
            )
            return {
                "artist": artist,
                "title": resolved_title,
                "confidence": confidence,
            }
        logger.info(
            "[MUSIC][LYRICS][TITLE_ARTIST_RESPONSE_REJECTED] "
            "provider=%s model=%s artist_present=%s confidence=%s title_match=%s",
            "gemini" if use_gemini else "groq",
            model,
            bool(artist),
            confidence or "missing",
            bool(
                resolved_title
                and normalize_match_text(resolved_title)
                == normalize_match_text(raw_title)
            ),
        )
        if confidence in {"low", "medium", "низкая", "средняя"}:
            continue
    return None


def resolve_tracks_from_lyrics_with_status(
    client,
    lyric_fragment: str,
    *,
    classifier_model: str,
    completion: Callable[..., Any],
    logger,
    fallback_models: Iterable[str] = (),
    rejected_tracks: Iterable[tuple[str, str]] | None = None,
    cancel_event: threading.Event | None = None,
    deadline: SearchDeadline | None = None,
    gemini_completion: Callable[..., str] | None = None,
    gemini_models: Iterable[str] = (),
) -> tuple[list[dict[str, str]], bool]:
    """Normalize a natural query and resolve track candidates with nonsense detection.

    Returns ``(candidates, is_nonsense)``. When Gemini models are configured,
    they run first in order and fall back gracefully to the Groq cascade.
    """
    raw = " ".join(str(lyric_fragment or "").split())
    gemini_cascade = tuple(
        dict.fromkeys(
            model.strip()
            for model in tuple(gemini_models)
            if isinstance(model, str) and model.strip()
        )
    )
    has_gemini = callable(gemini_completion) and bool(gemini_cascade)
    if not raw or (not client and not has_gemini) or (
        cancel_event is not None and cancel_event.is_set()
    ):
        return [], False

    started_at = time.monotonic()
    operation_timeout = 4.5 if deadline is not None else 6.0

    def remaining_timeout() -> float:
        remaining = operation_timeout - (time.monotonic() - started_at)
        if deadline is not None:
            remaining = min(remaining, deadline.remaining_seconds())
        return max(0.0, remaining)

    rejected_items = tuple(rejected_tracks or ())
    rejected = {
        _normalise_track_identity(item[0], item[1])
        for item in rejected_items
        if isinstance(item, (tuple, list)) and len(item) == 2
    }
    rejected_prompt = [
        {"artist": item[0].title(), "title": item[1].title()}
        for item in rejected_items
        if isinstance(item, (tuple, list))
        and len(item) == 2
        and isinstance(item[0], str)
        and isinstance(item[1], str)
    ][:5]
    groq_models = (
        tuple(
            dict.fromkeys(
                model.strip()
                for model in (classifier_model, *tuple(fallback_models))
                if isinstance(model, str) and model.strip()
            )
        )
        if client
        else ()
    )
    if not gemini_cascade and not groq_models:
        return [], False

    raw_normalized = normalize_match_text(raw)
    placeholders = {
        "unknown", "unknown artist", "unknown song", "неизвестно",
        "неизвестный исполнитель", "неизвестная песня",
        "название", "исполнитель", "n/a", "none", "null",
    }
    system_prompt = (
        "Ты музыкальный нормализатор и исследователь. Пользователь прислал "
        "естественный запрос для поиска песни. Выполни строго 4 шага:\n"
        "1) Мысленно очисти разговорные вводные слова («там поётся вроде...», "
        "«услышал песню...», «а скинь мне песню...» и т.п.).\n"
        "2) Определи реальную песню по смыслу, строчке, опечатке или русскому "
        "транслиту английского текста (например, «май харт вил гоу он» -> "
        "Celine Dion — My Heart Will Go On). Учитывай русскоязычную, СНГ и "
        "зарубежную музыку, рэп, инди, поп, рок и TikTok-хиты.\n"
        "3) Распознай бессмысленный набор слов, спам или не-музыкальную абракадабру "
        "(если это бессмыслица вроде «фывапр абвгд» или «природа - огонь» без "
        "реальной песни — укажи is_nonsense: true).\n"
        "4) Не повторяй сырую строчку запроса как название песни и не выдумывай "
        "несуществующие треки. Верни строго JSON без пояснений: "
        '{"is_nonsense": false, "candidates": [{"artist": "...", "title": "...", '
        '"confidence": "high|medium"}]} (до 3 кандидатов). Если песню определить '
        'нельзя и это бессмыслица — {"is_nonsense": true, "candidates": []}; '
        'если просто неизвестно — {"is_nonsense": false, "candidates": []}.'
    )
    if rejected_prompt:
        system_prompt += (
            " Не предлагай следующие уже отклонённые варианты: "
            + json.dumps(rejected_prompt, ensure_ascii=False)
            + "."
        )

    def parse_response(content: str) -> tuple[bool, list[dict[str, str]], bool]:
        cleaned = content.strip()
        fence = chr(96) * 3
        if cleaned.startswith(fence):
            cleaned = cleaned.split("\n", 1)[-1].strip()
            if cleaned.endswith(fence):
                cleaned = cleaned[:-3].strip()
        if cleaned[:4].casefold() == "json":
            cleaned = cleaned[4:].strip()
        try:
            parsed = json.loads(cleaned)
        except json.JSONDecodeError:
            match = re.search(r"\{", cleaned)
            if match is None:
                return False, [], False
            try:
                parsed, _ = json.JSONDecoder().raw_decode(cleaned[match.start():])
            except json.JSONDecodeError:
                return False, [], False
        if not isinstance(parsed, dict):
            return False, [], False
        allowed_top_keys = {"candidates", "is_nonsense"}
        if (
            not set(parsed).issubset(allowed_top_keys)
            or "candidates" not in parsed
            or not isinstance(parsed.get("candidates"), list)
        ):
            return False, [], False
        raw_nonsense = parsed.get("is_nonsense", False)
        if not isinstance(raw_nonsense, bool):
            return False, [], False
        if raw_nonsense:
            return True, [], True

        result: list[dict[str, str]] = []
        seen: set[tuple[str, str]] = set()
        malformed_candidates = False
        allowed_item_keys = {"artist", "title", "confidence"}
        for item in parsed["candidates"][:3]:
            if (
                not isinstance(item, dict)
                or not {"artist", "title"}.issubset(item)
                or not set(item).issubset(allowed_item_keys)
            ):
                malformed_candidates = True
                continue
            artist, title = item.get("artist"), item.get("title")
            if not isinstance(artist, str) or not isinstance(title, str):
                malformed_candidates = True
                continue
            confidence_raw = item.get("confidence")
            confidence = None
            if confidence_raw is not None:
                if not isinstance(confidence_raw, str):
                    malformed_candidates = True
                    continue
                normalized_conf = confidence_raw.strip().casefold()
                if normalized_conf == "low":
                    continue
                if normalized_conf not in {"high", "medium"}:
                    malformed_candidates = True
                    continue
                confidence = normalized_conf
            artist = " ".join(artist.split()).strip(" -—:")
            title = " ".join(title.split()).strip(" -—:")
            if (
                not artist or not title or len(artist) > 120 or len(title) > 180
                or artist.casefold() in placeholders
                or title.casefold() in placeholders
            ):
                continue
            normalized_title = normalize_match_text(title)
            raw_tokens = set(raw_normalized.split())
            title_tokens = set(normalized_title.split())
            shared_tokens = len(raw_tokens & title_tokens)
            is_lyric_echo = normalized_title == raw_normalized or (
                len(title_tokens) >= 4
                and shared_tokens >= 4
                and min(
                    shared_tokens / max(1, len(raw_tokens)),
                    shared_tokens / max(1, len(title_tokens)),
                ) >= 0.85
            )
            if len(raw_tokens) >= 4 and is_lyric_echo:
                continue
            identity = _normalise_track_identity(artist, title)
            if identity in rejected or identity in seen:
                continue
            seen.add(identity)
            entry: dict[str, str] = {"artist": artist, "title": title}
            if confidence is not None:
                entry["confidence"] = confidence
            result.append(entry)
        if malformed_candidates and not result and parsed["candidates"]:
            return False, [], False
        return True, result, False

    if has_gemini:
        for index, model in enumerate(gemini_cascade):
            if remaining_timeout() <= 0 or (
                cancel_event is not None and cancel_event.is_set()
            ):
                break
            per_model_cap = (
                1.8
                if (index < len(gemini_cascade) - 1 or groq_models)
                else remaining_timeout()
            )
            timeout = min(remaining_timeout(), per_model_cap)
            if timeout <= 0:
                break
            try:
                content = str(
                    gemini_completion(
                        model=model,
                        system_prompt=system_prompt,
                        user_prompt=raw,
                        timeout=timeout,
                        max_output_tokens=360,
                    )
                    or ""
                ).strip()
            except Exception as exc:
                logger.debug(
                    "Gemini lyrics-to-track model failed. model=%s error_type=%s",
                    model,
                    type(exc).__name__,
                )
                continue
            if cancel_event is not None and cancel_event.is_set():
                return [], False
            if not content:
                continue
            valid, candidates, is_nonsense = parse_response(content)
            if valid and (candidates or is_nonsense):
                return candidates, is_nonsense
            if valid:
                logger.debug(
                    "Gemini lyrics-to-track model returned a valid empty result. model=%s",
                    model,
                )
                continue
            logger.debug(
                "Gemini lyrics-to-track model returned invalid JSON. model=%s",
                model,
            )

    for index, model in enumerate(groq_models):
        if remaining_timeout() <= 0 or (
            cancel_event is not None and cancel_event.is_set()
        ):
            break
        content = ""
        for token_budget in (700, 900):
            remaining = remaining_timeout()
            if remaining <= 0:
                break
            timeout = (
                min(remaining, 2.2) if index < len(groq_models) - 1 else remaining
            )
            try:
                response = completion(
                    client,
                    usage_type="music_classifier",
                    model=model,
                    messages=[
                        {"role": "system", "content": system_prompt},
                        {"role": "user", "content": raw},
                    ],
                    temperature=0,
                    max_completion_tokens=token_budget,
                    reasoning_effort="low",
                    timeout=timeout,
                )
                content = str(response.choices[0].message.content or "").strip()
            except Exception as exc:
                logger.debug(
                    "Lyrics-to-track model failed. model=%s error_type=%s",
                    model,
                    type(exc).__name__,
                )
                content = ""
                break
            if content:
                break
            logger.debug(
                "Lyrics-to-track model returned empty content. model=%s token_budget=%s",
                model,
                token_budget,
            )
        if cancel_event is not None and cancel_event.is_set():
            return [], False
        if not content:
            continue
        valid, candidates, is_nonsense = parse_response(content)
        if valid:
            return candidates, is_nonsense
        logger.debug(
            "Lyrics-to-track model returned invalid JSON. model=%s",
            model,
        )

    return [], False


def resolve_tracks_from_lyrics(
    client,
    lyric_fragment: str,
    *,
    classifier_model: str,
    completion: Callable[..., Any],
    logger,
    fallback_models: Iterable[str] = (),
    rejected_tracks: Iterable[tuple[str, str]] | None = None,
    cancel_event: threading.Event | None = None,
    deadline: SearchDeadline | None = None,
    gemini_completion: Callable[..., str] | None = None,
    gemini_models: Iterable[str] = (),
) -> list[dict[str, str]]:
    """Resolve a lyric clue through an ordered, conservative model cascade."""
    candidates, _is_nonsense = resolve_tracks_from_lyrics_with_status(
        client,
        lyric_fragment,
        classifier_model=classifier_model,
        completion=completion,
        logger=logger,
        fallback_models=fallback_models,
        rejected_tracks=rejected_tracks,
        cancel_event=cancel_event,
        deadline=deadline,
        gemini_completion=gemini_completion,
        gemini_models=gemini_models,
    )
    return candidates
