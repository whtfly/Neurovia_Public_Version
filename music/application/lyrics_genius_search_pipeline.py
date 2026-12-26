"""Bounded Genius search pipeline and provider outcome metadata."""

import hashlib
import json
import logging
import re
import threading
import time
from typing import Any
from music.domain.identity import parse_provider_track_title
from music.domain.models.search_deadline import SearchDeadline
from music.domain.lyrics_matching import _normalise, _significant_lyric_words
from music.domain.results.provider_outcome import ProviderStatus

logger = logging.getLogger("music.lyrics")
LYRIC_SEARCH_CLUE_LIMIT = 2
LYRICS_SEARCH_TIMEOUT_SECONDS = 30.0


class LyricsGeniusSearchPipelineMixin:
    """Execute bounded Genius search and candidate verification workflow."""

    @staticmethod
    def _result_cache_key(query: str, context: str | None) -> str:
        raw = f"{_normalise(query)}\\0{_normalise(context or '')}"
        return hashlib.sha256(raw.encode("utf-8")).hexdigest()

    def _get_cached_result(self, key: str) -> dict | None:
        cache = getattr(self, "cache", None)
        if cache is None:
            return None
        try:
            cached = cache.get_search_outcome("lyrics_pipeline:v1", key, 1)
        except Exception:
            logger.warning("Genius pipeline cache read failed.", exc_info=True)
            return None
        if cached is None or cached.status not in {
            ProviderStatus.OK,
            ProviderStatus.OK,
        }:
            return None
        for item in cached.items:
            if not isinstance(item, dict):
                continue
            raw_metadata = item.get("raw_metadata")
            payload = (
                raw_metadata.get("lyrics_pipeline_payload")
                if isinstance(raw_metadata, dict)
                else None
            )
            if not isinstance(payload, str):
                continue
            try:
                result = json.loads(payload)
            except (TypeError, ValueError):
                continue
            if isinstance(result, dict):
                return result
        return None

    def _store_cached_result(self, key: str, result: dict) -> None:
        cache = getattr(self, "cache", None)
        if cache is None:
            return
        try:
            payload = json.dumps(
                result,
                ensure_ascii=False,
                separators=(",", ":"),
            )
            cache_item = {
                "artist": str(result.get("artist") or ""),
                "title": str(result.get("title") or ""),
                "url": str(result.get("url") or ""),
                "raw_metadata": {"lyrics_pipeline_payload": payload},
            }
            cache.set_search(
                "lyrics_pipeline:v1",
                key,
                1,
                [cache_item],
                ttl_seconds=15 * 60,
            )
        except Exception:
            logger.warning("Genius pipeline cache write failed.", exc_info=True)

    def search(
        self,
        query: str,
        context: str | None = None,
        cancel_event: threading.Event | None = None,
        force_lyric_search: bool = False,
        force_title_search: bool = False,
        deadline: SearchDeadline | None = None,
        outcome_recorder=None,
    ) -> dict | None:
        """Ищет кандидатов по текущей подсказке и предыдущим репликам.

        Возвращает метаданные и список кандидатов. Не считает первый
        результат Genius автоматически правильным.
        """
        outcome_recorded = False

        def record_outcome(status, *, error_type=None, retryable=False):
            nonlocal outcome_recorded
            outcome_recorded = True
            if outcome_recorder is not None:
                outcome_recorder(
                    status,
                    error_type=error_type,
                    retryable=retryable,
                )

        def search_lyric_fragment_safely(*args, **kwargs):
            """Keep later Genius search strategies available after one endpoint fails."""
            try:
                return self._search_lyric_fragment(*args, **kwargs)
            except Exception as exc:
                if not outcome_recorded:
                    status = (
                        ProviderStatus.TIMEOUT
                        if isinstance(exc, TimeoutError)
                        or "timeout" in type(exc).__name__.casefold()
                        else ProviderStatus.ERROR
                    )
                    record_outcome(
                        status,
                        error_type=type(exc).__name__,
                        retryable=True,
                    )
                logger.warning(
                    "Genius lyric-fragment search failed; continuing fallback stages. "
                    "error_type=%s",
                    type(exc).__name__,
                )
                return []

        # Genius выполняет синхронные HTTP-запросы, поэтому отмена
        # кооперативная: останавливаем работу до начала и между обращениями к источникам;
        # уже выполняющийся запрос ограничен настроенным таймаутом Genius.
        if cancel_event is not None and cancel_event.is_set():
            return None
        if deadline is not None and deadline.expired():
            record_outcome(
                ProviderStatus.TIMEOUT,
                error_type="DeadlineExceeded",
                retryable=True,
            )
            return None

        explicit_artist, explicit_title = parse_provider_track_title(query)
        explicit_track = (
            {"artist": explicit_artist, "title": explicit_title}
            if explicit_artist and explicit_title and len(str(query).split()) <= 8
            else None
        )

        cache_key = self._result_cache_key(query, context)
        if force_lyric_search:
            cache_key += "\\0lyric-fragment"
        if force_title_search:
            cache_key += "\\0title-search"
        cached_result = self._get_cached_result(cache_key)
        if cached_result is not None:
            if explicit_track:
                cached_candidates = [
                    candidate
                    for candidate in cached_result.get("candidates", [])
                    if self._explicit_track_candidate_matches(candidate, explicit_track)
                ]
                if not cached_candidates:
                    return None
                cached_result["candidates"] = cached_candidates
                cached_result.update(
                    {
                        "artist": cached_candidates[0]["artist"],
                        "title": cached_candidates[0]["title"],
                        "url": cached_candidates[0].get("url", ""),
                        "is_artist_query": False,
                    }
                )
            logger.info(
                "[MUSIC][LYRICS][CACHE_HIT] candidates=%s",
                len(cached_result.get("candidates", [])),
            )
            return cached_result

        if not self._genius_token_available:
            logger.warning("Genius API не настроен: отсутствует GENIUS_TOKEN.")
            return None

        clean_query = self._clean_query(query)
        if not clean_query:
            return None

        # Ограничиваем полную операцию поиска в Genius, включая подготовку подсказки
        # и проверку кандидатов. Для активных HTTP-запросов сохраняется
        # таймаут шесть секунд; после общего срока новые запросы не начинаются.
        deadline_at = time.monotonic() + LYRICS_SEARCH_TIMEOUT_SECONDS
        if deadline is not None:
            deadline_at = min(deadline_at, deadline.expires_at)
        planner_deadline = SearchDeadline(deadline_at)
        planned_queries = (
            []
            if explicit_track
            else self._extract_lyric_queries(
                query,
                deadline=planner_deadline,
            )
        )
        if (
            cancel_event is not None and cancel_event.is_set()
        ) or time.monotonic() >= deadline_at:
            if (
                cancel_event is None or not cancel_event.is_set()
            ) and not outcome_recorded and time.monotonic() >= deadline_at:
                record_outcome(
                    ProviderStatus.TIMEOUT,
                    error_type="DeadlineExceeded",
                    retryable=True,
                )
            return None
        if not planned_queries:
            planned_queries = [clean_query]

        # Фраза «Нет, Кишлак поёт» содержит подсказку об исполнителе, а не текст песни.
        # Удаляем разговорное отрицание и ищем в каталоге этого исполнителя.
        raw_artist_query = re.sub(
            r"[^\w\s]",
            " ",
            query or "",
            flags=re.UNICODE,
        )
        raw_artist_query = " ".join(raw_artist_query.split())
        artist_hint_match = re.fullmatch(
            r"(?:нет\s+)?(.+?)\s+по[её]т",
            raw_artist_query,
            flags=re.IGNORECASE,
        )
        artist_hint = artist_hint_match.group(1).strip() if artist_hint_match else None
        # В коротком уточнении может быть назван исполнитель, а предыдущие подсказки
        # остаются в контексте. Ищем каталог исполнителя напрямую, сохраняя проверку текста
        # чтобы не принять фрагмент из трёх слов за название песни.
        context_artist_hint = (
            clean_query
            if not artist_hint and context and 2 <= len(clean_query.split()) <= 3
            else None
        )
        lookup_query = artist_hint or context_artist_hint or clean_query

        genius = None
        try:
            genius = self._create_genius_client(
                deadline=planner_deadline,
                cancel_event=cancel_event,
            )

            title_candidates: list[dict[str, str]] = []
            matched_artist = None
            lyric_queries = [] if artist_hint or explicit_track else planned_queries

            # Предыдущие пользовательские реплики сохраняют дополнительные
            # строчки, которые помогают отличить похожие песни.
            if context and not explicit_track:
                for line in context.splitlines():
                    role, separator, content = line.partition(":")
                    if separator and role.strip().lower() == "user":
                        # Сохраняем прежнюю формулировку фрагмента без изменений. Очистка команды
                        # удаляет частые слова, которые могут быть важны
                        # в запомненной строке (например, «буду твоим»).
                        clue = re.sub(
                            r"[^\w\s]",
                            " ",
                            content,
                            flags=re.UNICODE,
                        )
                        clue = " ".join(clue.split()[:20])
                        if clue and clue not in lyric_queries:
                            lyric_queries.append(clue)

            # Голосуем совпадениями по нескольким независимым подсказкам:
            # трек, найденный по двум строкам, получает приоритет над
            # случайным совпадением только по одной.
            lyric_scores: dict[tuple[str, str], dict[str, Any]] = {}
            first_seen = 0

            # Используем не более двух независимых подсказок. Для длинной фразы
            # выполняем один дополнительный поиск по окончанию вместо трёх пересекающихся
            # запросов: это ограничивает задержку Genius и не отбрасывает
            # исходную формулировку.
            for clue in lyric_queries[-LYRIC_SEARCH_CLUE_LIMIT:]:
                if cancel_event is not None and cancel_event.is_set():
                    return None
                if time.monotonic() >= deadline_at:
                    break
                variants = [clue]
                words = clue.split()
                if len(words) > 7:
                    variants.append(" ".join(words[-7:]))

                clue_seen: set[tuple[str, str]] = set()
                for variant in dict.fromkeys(variants):
                    if cancel_event is not None and cancel_event.is_set():
                        return None
                    if time.monotonic() >= deadline_at:
                        break
                    hits = search_lyric_fragment_safely(
                        genius,
                        variant,
                        cancel_event=cancel_event,
                        deadline=deadline_at,
                        outcome_recorder=record_outcome,
                    )
                    if cancel_event is not None and cancel_event.is_set():
                        return None
                    for rank, candidate in enumerate(hits):
                        key = (
                            _normalise(candidate["artist"]),
                            _normalise(candidate["title"]),
                        )
                        if key in clue_seen:
                            continue
                        clue_seen.add(key)

                        if key not in lyric_scores:
                            lyric_scores[key] = {
                                "candidate": candidate,
                                "matches": 0,
                                "rank_total": 0,
                                "first_seen": first_seen,
                            }
                            first_seen += 1

                        score = lyric_scores[key]
                        score["matches"] += 1
                        score["rank_total"] += rank

            # Если исходная фраза дала слишком мало результатов, повторяем поиск
            # по 3–4 длинным значимым словам. Это помогает при шумном ASR и
            # не превращает всю длинную реплику в один слабый запрос.
            rare_fallback_used = False
            if len(lyric_scores) < 3 and lyric_queries:
                latest_words = _significant_lyric_words(lyric_queries[-1])
                rare_words = sorted(
                    set(word for word in latest_words if len(word) >= 5),
                    key=lambda word: (-len(word), word),
                )[:4]
                if len(rare_words) >= 3 and time.monotonic() < deadline_at:
                    rare_fallback_used = True
                    fallback_query = " ".join(rare_words)
                    fallback_hits = search_lyric_fragment_safely(
                        genius,
                        fallback_query,
                        cancel_event=cancel_event,
                        deadline=deadline_at,
                        outcome_recorder=record_outcome,
                    )
                    for rank, candidate in enumerate(fallback_hits):
                        key = (
                            _normalise(candidate["artist"]),
                            _normalise(candidate["title"]),
                        )
                        if key not in lyric_scores:
                            lyric_scores[key] = {
                                "candidate": candidate,
                                "matches": 0,
                                "rank_total": rank,
                                "first_seen": first_seen,
                            }
                            first_seen += 1

            lyric_candidates = [
                item["candidate"]
                for item in sorted(
                    lyric_scores.values(),
                    key=lambda item: (
                        -item["matches"],
                        item["rank_total"],
                        item["first_seen"],
                    ),
                )
            ]

            # Поиск по названию и каталогу исполнителя допустим только
            # для коротких запросов без контекста. Длинная фраза — это
            # почти наверняка фрагмент текста, и search_songs может вернуть
            # случайные совпадения по отдельным словам.
            is_short_lookup = bool(explicit_track) or (
                bool(artist_hint)
                or (
                    not force_lyric_search
                    and len(clean_query.split()) <= 2
                    and not context
                )
            )
            should_search_artist_catalog = bool(
                not force_title_search
                and not explicit_track
                and (
                    artist_hint
                    or context_artist_hint
                    or (
                        not force_lyric_search
                        and len(clean_query.split()) <= 2
                        and not context
                    )
                )
            )

            # An explicit "artist sings" hint is an artist lookup, not a
            # track-title query. Avoid spending an extra Genius request on the
            # same phrase before search_all + artist_songs resolve the catalog.
            if (
                is_short_lookup
                and (not should_search_artist_catalog or outcome_recorded)
                and not artist_hint
            ):
                try:
                    song_response = self._call_genius(
                        genius.search_songs,
                        clean_query,
                        per_page=5,
                        cancel_event=cancel_event,
                        deadline=deadline_at,
                        outcome_recorder=record_outcome,
                    )
                    if cancel_event is not None and cancel_event.is_set():
                        return None
                    if song_response:
                        title_candidates.extend(self._collect_hits(song_response))
                    if explicit_track:
                        title_candidates = [
                            candidate
                            for candidate in title_candidates
                            if self._explicit_track_candidate_matches(
                                candidate, explicit_track
                            )
                        ]
                except Exception:
                    logger.debug(
                        "Genius title search не сработал: %s",
                        clean_query,
                        exc_info=True,
                    )

            if should_search_artist_catalog:
                matched_artist, artist_tracks = self._search_artist_tracks(
                    genius,
                    lookup_query,
                    cancel_event=cancel_event,
                    deadline=deadline_at,
                        outcome_recorder=record_outcome,
                )
            # Если подсказка по строке нашла треки именно этого исполнителя,
            # ставим такие совпадения выше каталога популярных песен.
            same_artist_lyrics = [
                item
                for item in lyric_candidates
                if matched_artist
                and _normalise(item["artist"]) == _normalise(matched_artist)
            ]
            other_lyrics = [
                item for item in lyric_candidates if item not in same_artist_lyrics
            ]

            if matched_artist:
                candidates = (
                    same_artist_lyrics + artist_tracks + other_lyrics + title_candidates
                )
            elif is_short_lookup:
                candidates = lyric_candidates + title_candidates
            else:
                # Для текстовой подсказки показываем только результаты
                # поиска по тексту. Не подмешиваем выдачу по названию.
                candidates = lyric_candidates

            candidates = self._deduplicate(candidates)

            # Наличие результата поиска ещё не доказывает совпадение фрагмента песни.
            # Перед показом загружаем текст кандидата и проверяем характерные слова.
            if cancel_event is not None and cancel_event.is_set():
                return None

            if not is_short_lookup and candidates:
                candidates = self._verify_lyric_candidates(
                    genius,
                    candidates,
                    lyric_queries[-LYRIC_SEARCH_CLUE_LIMIT:],
                    cancel_event=cancel_event,
                    deadline=deadline_at,
                        outcome_recorder=record_outcome,
                )
                if cancel_event is not None and cancel_event.is_set():
                    return None

                # If the first verified result is still weak, spend one remaining
                # query on rare words even when Genius initially returned 3+ hits.
                if (
                    not rare_fallback_used
                    and lyric_queries
                    and (
                        not candidates
                        or float(candidates[0].get("_match_score", 0.0)) < 0.80
                    )
                    and time.monotonic() < deadline_at
                ):
                    latest_words = _significant_lyric_words(lyric_queries[-1])
                    rare_words = sorted(
                        set(word for word in latest_words if len(word) >= 5),
                        key=lambda word: (-len(word), word),
                    )[:4]
                    if len(rare_words) >= 3:
                        fallback_hits = search_lyric_fragment_safely(
                            genius,
                            " ".join(rare_words),
                            cancel_event=cancel_event,
                            deadline=deadline_at,
                        outcome_recorder=record_outcome,
                        )
                        existing_keys = {
                            (_normalise(item["artist"]), _normalise(item["title"]))
                            for item in candidates
                        }
                        extra_hits = [
                            item
                            for item in fallback_hits
                            if (
                                _normalise(item["artist"]),
                                _normalise(item["title"]),
                            )
                            not in existing_keys
                        ]
                        if extra_hits:
                            verified_extra = self._verify_lyric_candidates(
                                genius,
                                extra_hits,
                                lyric_queries[-LYRIC_SEARCH_CLUE_LIMIT:],
                                cancel_event=cancel_event,
                                deadline=deadline_at,
                        outcome_recorder=record_outcome,
                            )
                            candidates = self._deduplicate(candidates + verified_extra)
                same_artist_lyrics = [
                    item
                    for item in candidates
                    if matched_artist
                    and _normalise(item["artist"]) == _normalise(matched_artist)
                ]

            if time.monotonic() >= deadline_at and not outcome_recorded:
                record_outcome(
                    ProviderStatus.TIMEOUT,
                    error_type="DeadlineExceeded",
                    retryable=True,
                )
            if not candidates and not matched_artist:
                logger.info("Genius не нашёл кандидатов по запросу.")
                return None

            # Для запроса, состоящего только из имени исполнителя,
            # не объявляем случайный трек правильным.
            if matched_artist and not same_artist_lyrics:
                # Не назначаем случайный популярный трек ответом,
                # если пользователь назвал только исполнителя.
                primary = {
                    "artist": matched_artist,
                    "title": "",
                    "url": "",
                }
                is_artist_query = True
            elif matched_artist:
                primary = same_artist_lyrics[0]
                is_artist_query = False
            else:
                primary = candidates[0]
                is_artist_query = False

            logger.info(
                "Genius вернул %s кандидатов для запроса: %s",
                len(candidates),
                clean_query,
            )

            if time.monotonic() >= deadline_at and not outcome_recorded:
                record_outcome(
                    ProviderStatus.TIMEOUT,
                    error_type="DeadlineExceeded",
                    retryable=True,
                )
            result = {
                "artist": primary["artist"],
                "title": primary["title"],
                "url": primary["url"],
                "is_artist_query": is_artist_query,
                "candidates": candidates[:10],
            }
            # A result assembled after one or more failed provider calls is
            # usable for this request, but must not poison the full-success cache.
            if not outcome_recorded:
                self._store_cached_result(cache_key, result)
            return result

        except Exception as exc:
            record_outcome(
                ProviderStatus.ERROR,
                error_type=type(exc).__name__,
            )
            logger.exception(
                "Не удалось выполнить поиск через Genius: %s",
                query,
            )
            return None
        finally:
            self._close_genius_session(genius)
