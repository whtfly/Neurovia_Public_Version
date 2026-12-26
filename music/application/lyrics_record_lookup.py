"""Resolve one lyric record from Genius and LRCLIB candidates."""

import hashlib
import inspect
import logging
import re
import threading
import time
from copy import deepcopy
from difflib import SequenceMatcher
from typing import Any


from music.domain.identity import _genius_lyrics_record_id
from music.domain.metadata_sanitizer import (
    sanitize_track_metadata,
    split_collaborator_artists,
)
from music.domain.models.search_deadline import SearchDeadline
from music.domain.text_normalization import (
    normalize_text,
    normalize_match_text,
    transliterate_phonetic_ru_en,
    transliterate_words,
)
from music.domain.verification import clean_genius_lyrics
from music.domain.errors import (
    SingleFlightCancelled,
    SingleFlightTimeout,
)
from music.application.lyrics_constants import LYRICS_SEARCH_TIMEOUT_SECONDS
from music.domain.lyrics_matching import (
    _artist_name_similarity,
    _clean_genius_metadata,
    _find_contiguous_lyric_match,
    _lyric_match_score,
    _lyrics_payload_quality,
    _normalise,
    _significant_lyric_words,
)

logger = logging.getLogger("music.lyrics")


def _artist_identity_keys(value: object) -> set[str]:
    """Normalize collaborator names and their common transliterations."""
    keys: set[str] = set()
    for artist in split_collaborator_artists(value):
        normalized = normalize_match_text(artist)
        if not normalized:
            continue
        keys.add(normalized)
        compact = re.sub(r"[\W_]+", "", normalized)
        if compact:
            keys.add(compact)
        phonetic = transliterate_phonetic_ru_en(artist)
        latin = transliterate_words(artist)
        keys.add(normalize_match_text(phonetic))
        keys.add(normalize_match_text(latin))
        keys.add(normalize_match_text(transliterate_words(phonetic)))
        keys.add(normalize_match_text(transliterate_phonetic_ru_en(latin)))
    return {key for key in keys if key}


def _artists_compatible(expected_artist: object, actual_artist: object) -> bool:
    """Return whether two artist strings share a collaborator identity."""
    if _artist_name_similarity(expected_artist, actual_artist) == 1.0:
        return True
    expected = _artist_identity_keys(expected_artist)
    actual = _artist_identity_keys(actual_artist)
    if expected.intersection(actual):
        return True
    return any(
        _artist_name_similarity(left, right) >= 0.88
        for left in expected
        for right in actual
        if len(left) >= 5 and len(right) >= 5
    )


class LyricsRecordLookupMixin:
    """Resolve a single record while preserving provider fallback semantics."""

    def find_lyrics_record(
        self,
        query: str,
        *,
        cancel_event: threading.Event | None = None,
        require_lyrics: bool = False,
        genius_result: dict[str, Any] | None = None,
        deadline: SearchDeadline | None = None,
        track_name: str | None = None,
        artist_name: str | None = None,
    ) -> dict[str, Any] | None:
        """Coalesce identical record lookups with caller-local wait cancellation."""
        genius_candidates = (
            genius_result.get("candidates", [])
            if isinstance(genius_result, dict)
            else []
        )
        genius_key = tuple(
            (
                normalize_text(str(item.get("artist") or "")),
                normalize_text(str(item.get("title") or "")),
                str(item.get("url") or ""),
                hashlib.sha256(
                    str(item.get("_verified_lyrics") or "").encode("utf-8")
                ).hexdigest(),
            )
            for item in genius_candidates[:5]
            if isinstance(item, dict)
        )
        normalized_query = normalize_text(query)
        normalized_track = normalize_text(track_name or "")
        normalized_artist = normalize_text(artist_name or "")
        key = (
            (
                "lrclib-lookup",
                normalized_query,
                bool(require_lyrics),
                genius_key,
            )
            if not normalized_track and not normalized_artist
            else (
                "lrclib-lookup",
                normalized_query,
                bool(require_lyrics),
                normalized_track,
                normalized_artist,
                genius_key,
            )
        )
        # A cancellable caller must own its provider cancellation signal.
        # SingleFlight followers deliberately cannot cancel shared work, so
        # cancellable lookups use the uncached path just like music search.
        operation_deadline = deadline or SearchDeadline(
            time.monotonic() + LYRICS_SEARCH_TIMEOUT_SECONDS
        )

        def execute_lookup(operation_cancel_event):
            lookup_kwargs = {
                "cancel_event": operation_cancel_event,
                "require_lyrics": require_lyrics,
                "genius_result": genius_result,
                "deadline": operation_deadline,
            }
            if track_name:
                lookup_kwargs["track_name"] = track_name
            if artist_name:
                lookup_kwargs["artist_name"] = artist_name
            return self._run_find_lyrics_record_uncached(query, **lookup_kwargs)

        try:
            if cancel_event is not None:
                # A cancellable request must never become the leader of shared
                # provider work: its cancellation belongs only to this caller.
                return deepcopy(execute_lookup(cancel_event))
            result = self._single_flight.do(
                key,
                lambda: execute_lookup(None),
                deadline=operation_deadline,
            )
            return deepcopy(result)
        except (SingleFlightCancelled, SingleFlightTimeout):
            return None

    def _run_find_lyrics_record_uncached(
        self,
        query: str,
        *,
        cancel_event: threading.Event | None,
        require_lyrics: bool,
        genius_result: dict[str, Any] | None,
        deadline: SearchDeadline,
        track_name: str | None = None,
        artist_name: str | None = None,
    ) -> dict[str, Any] | None:
        """Run one lookup with an explicit deadline across provider calls."""
        lookup_kwargs = {
            "cancel_event": cancel_event,
            "require_lyrics": require_lyrics,
            "genius_result": genius_result,
            "deadline": deadline,
        }
        if track_name:
            lookup_kwargs["track_name"] = track_name
        if artist_name:
            lookup_kwargs["artist_name"] = artist_name
        return self._find_lyrics_record_uncached(query, **lookup_kwargs)

    def _find_lyrics_record_uncached(
        self,
        query: str,
        *,
        cancel_event: threading.Event | None = None,
        require_lyrics: bool = False,
        genius_result: dict[str, Any] | None = None,
        deadline: SearchDeadline | None = None,
        track_name: str | None = None,
        artist_name: str | None = None,
    ) -> dict[str, Any] | None:
        """Находит песню, кэширует ответ источника и возвращает метаданные с текстом."""
        if cancel_event is not None and cancel_event.is_set():
            return None
        if deadline is not None and deadline.expired():
            return None

        parser = self._parse_song_query
        try:
            parser_parameters = inspect.signature(parser).parameters
        except (TypeError, ValueError):
            parser_parameters = {}
        accepts_extra_keywords = any(
            parameter.kind is inspect.Parameter.VAR_KEYWORD
            for parameter in parser_parameters.values()
        )
        parser_kwargs = {}
        if "cancel_event" in parser_parameters or accepts_extra_keywords:
            parser_kwargs["cancel_event"] = cancel_event
        if "deadline" in parser_parameters or accepts_extra_keywords:
            parser_kwargs["deadline"] = deadline
        terms = parser(query, **parser_kwargs)
        track_name = str(track_name or terms.get("track_name") or "").strip() or None
        artist_name = str(artist_name or terms.get("artist_name") or "").strip() or None
        if track_name:
            sanitized_query = sanitize_track_metadata(track_name, artist_name)
            track_name = sanitized_query.canonical_title or track_name
            artist_name = sanitized_query.canonical_artist or artist_name
        terms = {**terms, "track_name": track_name, "artist_name": artist_name}
        lyric_fragment = terms.get("lyric_fragment")
        logger.info(
            "[LRCLIB][LOOKUP][START] query_fields=%s require_lyrics=%s",
            ",".join(key for key, value in terms.items() if value),
            require_lyrics,
        )

        def search_lrclib(params: dict[str, str]):
            """Call current and legacy provider overrides without dropping budgets."""
            search_method = self._lrclib_search_outcome
            try:
                search_parameters = inspect.signature(search_method).parameters
            except (TypeError, ValueError):
                search_parameters = {}
            accepts_extra_keywords = any(
                parameter.kind is inspect.Parameter.VAR_KEYWORD
                for parameter in search_parameters.values()
            )
            search_kwargs = {}
            if "cancel_event" in search_parameters or accepts_extra_keywords:
                search_kwargs["cancel_event"] = cancel_event
            if "deadline" in search_parameters or accepts_extra_keywords:
                search_kwargs["deadline"] = deadline
            return search_method(params, **search_kwargs)

        records: list[dict[str, Any]] = []
        seen: set[tuple[str, str, str]] = set()
        resolved_genius: dict[str, Any] | None = None
        genius_candidates_count = 0
        genius_candidates_rejected = 0
        genius_candidates_without_lyrics = 0

        def verified_genius_record() -> dict[str, Any] | None:
            """Build and persist the strongest locally verified Genius lyric record."""
            if not require_lyrics or not lyric_fragment or not resolved_genius:
                return None

            nonlocal genius_candidates_without_lyrics

            for candidate in resolved_genius.get("candidates", [])[:3]:
                lyrics = candidate.get("_verified_lyrics")
                if not isinstance(lyrics, str) or not lyrics.strip():
                    genius_candidates_without_lyrics += 1
                    continue
                title = _clean_genius_metadata(candidate.get("title") or "")
                artist = _clean_genius_metadata(candidate.get("artist") or "")
                sanitized_candidate = sanitize_track_metadata(title, artist)
                title = sanitized_candidate.canonical_title
                artist = sanitized_candidate.canonical_artist or artist
                match_score = float(
                    candidate.get("_match_score")
                    or _lyric_match_score(lyric_fragment, lyrics)
                )
                if not title or not artist or match_score < 0.80:
                    continue

                source_url = str(candidate.get("url") or "").strip()
                record_id = _genius_lyrics_record_id(artist, title, source_url)
                record = {
                    "id": record_id,
                    "trackName": title,
                    "artistName": artist,
                    "albumName": "",
                    "duration": None,
                    "instrumental": False,
                    "plainLyrics": lyrics.strip(),
                    "syncedLyrics": None,
                    "provider": "GENIUS",
                    "source_url": source_url,
                    "_query_terms": terms,
                    "_match_score": match_score,
                }
                cache_status = "disabled"
                if self.cache is not None:
                    try:
                        self.cache.set_lyrics_record(record_id, record)
                        cache_status = "stored"
                    except Exception:
                        cache_status = "write_failed"
                        logger.warning(
                            "Genius lyric cache write failed.", exc_info=True
                        )
                logger.info(
                    "[LYRICS][GENIUS_FALLBACK] track_id=%s title=%r artist=%r "
                    "cache=%s lyrics_chars=%s",
                    record_id,
                    title,
                    artist,
                    cache_status,
                    len(lyrics),
                )
                return record
            return None

        def genius_short_fragment_record() -> dict[str, Any] | None:
            """Resolve 3+ word title-only input through Genius lyric search."""
            if (
                not require_lyrics
                or not track_name
                or artist_name
                or lyric_fragment
                or not 3 <= len(track_name.split()) <= 4
                or not self._genius_token_available
                or (cancel_event is not None and cancel_event.is_set())
            ):
                return None
            result = self.search(
                track_name,
                cancel_event=cancel_event,
                force_lyric_search=True,
                deadline=deadline,
            )
            candidates = (
                result.get("candidates", []) if isinstance(result, dict) else []
            )
            for candidate in candidates[:3]:
                lyrics = candidate.get("_verified_lyrics")
                if not isinstance(lyrics, str) or not lyrics.strip():
                    continue
                score = _lyric_match_score(track_name, lyrics)
                if score < 0.80:
                    continue
                title = _clean_genius_metadata(candidate.get("title") or "")
                artist = _clean_genius_metadata(candidate.get("artist") or "")
                sanitized_candidate = sanitize_track_metadata(title, artist)
                title = sanitized_candidate.canonical_title
                artist = sanitized_candidate.canonical_artist or artist
                if not title or not artist:
                    continue
                source_url = str(candidate.get("url") or "").strip()
                record_id = _genius_lyrics_record_id(artist, title, source_url)
                record = {
                    "id": record_id,
                    "trackName": title,
                    "artistName": artist,
                    "albumName": "",
                    "duration": None,
                    "instrumental": False,
                    "plainLyrics": lyrics.strip(),
                    "syncedLyrics": None,
                    "provider": "GENIUS",
                    "source_url": source_url,
                    "_query_terms": {**terms, "lyric_fragment": track_name},
                    "_match_score": score,
                }
                if self.cache is not None:
                    try:
                        self.cache.set_lyrics_record(record_id, record)
                    except Exception:
                        logger.warning(
                            "Genius short-fragment cache write failed.", exc_info=True
                        )
                return record
            return None

        def genius_title_record() -> dict[str, Any] | None:
            """Использует Genius как проверенный резервный источник для явно заданного названия."""
            if not require_lyrics or not track_name or not self._genius_token_available:
                return None
            if cancel_event is not None and cancel_event.is_set():
                return None

            nonlocal genius_candidates_count
            nonlocal genius_candidates_rejected
            nonlocal genius_candidates_without_lyrics

            genius = None
            try:
                # Candidate discovery and lyric retrieval share one budget.
                # Starting the deadline after self.search() could double this
                # fallback stage when Genius discovery is already slow.
                genius_deadline = deadline or SearchDeadline(
                    time.monotonic() + LYRICS_SEARCH_TIMEOUT_SECONDS
                )
                search_method = self.search
                try:
                    search_parameters = inspect.signature(search_method).parameters
                except (TypeError, ValueError):
                    search_parameters = {}
                search_accepts_extra_keywords = any(
                    parameter.kind is inspect.Parameter.VAR_KEYWORD
                    for parameter in search_parameters.values()
                )
                search_kwargs = {}
                if "cancel_event" in search_parameters or search_accepts_extra_keywords:
                    search_kwargs["cancel_event"] = cancel_event
                if "deadline" in search_parameters or search_accepts_extra_keywords:
                    search_kwargs["deadline"] = genius_deadline
                if (
                    "force_title_search" in search_parameters
                    or search_accepts_extra_keywords
                ):
                    search_kwargs["force_title_search"] = True
                genius_result_for_title = search_method(track_name, **search_kwargs)
                candidates = (
                    genius_result_for_title.get("candidates", [])
                    if isinstance(genius_result_for_title, dict)
                    else []
                )
                genius_candidates_count += len(candidates)
                ranked_candidates: list[tuple[float, dict[str, str]]] = []
                query_tokens = set(_significant_lyric_words(track_name))
                for candidate in candidates[:10]:
                    title = _clean_genius_metadata(candidate.get("title") or "")
                    artist = _clean_genius_metadata(candidate.get("artist") or "")
                    sanitized_candidate = sanitize_track_metadata(title, artist)
                    title = sanitized_candidate.canonical_title
                    artist = sanitized_candidate.canonical_artist or artist
                    if not title or not artist:
                        genius_candidates_rejected += 1
                        continue

                    title_score = SequenceMatcher(
                        None, _normalise(track_name), _normalise(title)
                    ).ratio()
                    artist_score = (
                        1.0
                        if not artist_name or _artists_compatible(artist_name, artist)
                        else _artist_name_similarity(artist_name, artist)
                    )

                    if artist_name:
                        if title_score < 0.80 or artist_score < 0.80:
                            genius_candidates_rejected += 1
                            continue
                        score = (title_score + artist_score) / 2
                    elif len(query_tokens) >= 2:
                        title_tokens = set(_significant_lyric_words(title))
                        artist_tokens = set(_significant_lyric_words(artist))
                        combined_tokens = title_tokens | artist_tokens
                        combined_score = max(
                            SequenceMatcher(
                                None,
                                _normalise(track_name),
                                _normalise(f"{title} {artist}"),
                            ).ratio(),
                            SequenceMatcher(
                                None,
                                _normalise(track_name),
                                _normalise(f"{artist} {title}"),
                            ).ratio(),
                        )
                        has_title_and_artist = bool(
                            query_tokens & title_tokens and query_tokens & artist_tokens
                        )
                        all_tokens_present = query_tokens.issubset(combined_tokens)
                        if title_score >= 0.80:
                            score = title_score
                        elif has_title_and_artist and all_tokens_present:
                            score = max(0.85, combined_score)
                        else:
                            genius_candidates_rejected += 1
                            continue
                    else:
                        if title_score < 0.80:
                            genius_candidates_rejected += 1
                            continue
                        score = title_score

                    ranked_candidates.append(
                        (
                            score,
                            {
                                **candidate,
                                "title": title,
                                "artist": artist,
                            },
                        )
                    )

                # Genius может вернуть несколько URL/релизов одной и той же
                # композиции. Схлопываем их до проверки неоднозначности.
                unique_candidates: dict[
                    tuple[str, str], tuple[float, dict[str, str]]
                ] = {}
                for score, item in ranked_candidates:
                    key = (_normalise(item["artist"]), _normalise(item["title"]))
                    previous = unique_candidates.get(key)
                    if (
                        previous is None
                        or score > previous[0]
                        or (
                            score == previous[0]
                            and _lyrics_payload_quality(item)
                            > _lyrics_payload_quality(previous[1])
                        )
                    ):
                        unique_candidates[key] = (score, item)
                ranked_candidates = list(unique_candidates.values())
                ranked_candidates.sort(key=lambda item: item[0], reverse=True)
                if not ranked_candidates:
                    return None
                if (
                    len(ranked_candidates) > 1
                    and ranked_candidates[0][0] - ranked_candidates[1][0] < 0.08
                    and (
                        _normalise(ranked_candidates[0][1]["title"])
                        != _normalise(ranked_candidates[1][1]["title"])
                        or _normalise(ranked_candidates[0][1]["artist"])
                        != _normalise(ranked_candidates[1][1]["artist"])
                    )
                ):
                    logger.info(
                        "[LYRICS][GENIUS_FALLBACK][AMBIGUOUS] "
                        "title=%r candidates=%s top_score=%.4f second_score=%.4f",
                        track_name,
                        len(ranked_candidates),
                        ranked_candidates[0][0],
                        ranked_candidates[1][0],
                    )
                    return None

                if cancel_event is not None and cancel_event.is_set():
                    return None
                genius = self._create_genius_client(
                    deadline=genius_deadline,
                    cancel_event=cancel_event,
                )
                candidate = ranked_candidates[0][1]
                song = self._call_genius(
                    genius.search_song,
                    candidate["title"],
                    candidate["artist"],
                    cancel_event=cancel_event,
                    deadline=genius_deadline.expires_at,
                )
                lyrics = clean_genius_lyrics(
                    getattr(song, "lyrics", "") if song else ""
                )
                if not isinstance(lyrics, str) or not lyrics.strip():
                    genius_candidates_without_lyrics += 1
                    return None
                if (
                    lyric_fragment
                    and _find_contiguous_lyric_match(
                        _significant_lyric_words(lyric_fragment),
                        _significant_lyric_words(lyrics),
                    )
                    is None
                ):
                    genius_candidates_rejected += 1
                    logger.info(
                        "[LRCLIB][LOOKUP][GENIUS_FALLBACK_REJECTED] "
                        "reason=lyric_fragment_not_matched",
                    )
                    return None

                source_url = str(candidate.get("url") or "").strip()
                record_id = _genius_lyrics_record_id(
                    candidate["artist"],
                    candidate["title"],
                    source_url,
                )
                record = {
                    "id": record_id,
                    "trackName": candidate["title"],
                    "artistName": candidate["artist"],
                    "albumName": "",
                    "duration": None,
                    "instrumental": False,
                    "plainLyrics": lyrics.strip(),
                    "syncedLyrics": None,
                    "provider": "GENIUS",
                    "source_url": source_url,
                    "_query_terms": terms,
                }
                cache_status = "disabled"
                if self.cache is not None:
                    try:
                        self.cache.set_lyrics_record(record_id, record)
                        cache_status = "stored"
                    except Exception:
                        cache_status = "write_failed"
                        logger.warning(
                            "Genius title fallback cache write failed.",
                            exc_info=True,
                        )
                logger.info(
                    "[LYRICS][GENIUS_FALLBACK] track_id=%s title=%r artist=%r "
                    "cache=%s lyrics_chars=%s",
                    record_id,
                    candidate["title"],
                    candidate["artist"],
                    cache_status,
                    len(lyrics),
                )
                return record
            except Exception:
                logger.warning(
                    "Genius title fallback failed for query=%r.",
                    query,
                    exc_info=True,
                )
                return None
            finally:
                self._close_genius_session(genius)

        def add_records(items: list[dict[str, Any]]) -> None:
            """Append provider records once using stable ID and title identity."""
            for item in items:
                key = (
                    str(item.get("id") or ""),
                    _normalise(str(item.get("artistName") or "")),
                    _normalise(str(item.get("trackName") or "")),
                )
                if key not in seen:
                    seen.add(key)
                    records.append(item)

        def search_lrclib_records(
            params: dict[str, str],
        ) -> tuple[list[dict[str, Any]], bool]:
            """Return records and whether another LRCLIB query is meaningful."""
            outcome = search_lrclib(params)
            items = [
                item for item in outcome.items if isinstance(item, dict)
            ]
            can_continue = outcome.status.value in {
                "ok",
                "partial",
                "empty",
            }
            return items, can_continue

        lrclib_available = True
        if track_name and artist_name:
            items, lrclib_available = search_lrclib_records(
                {"track_name": track_name, "artist_name": artist_name}
            )
            add_records(items)
        elif track_name:
            # Без классификатора несколько слов могут быть названием вместе
            # с исполнителем. Полнотекстовый q-поиск не теряет эту комбинацию.
            params = (
                {"q": track_name}
                if len(_normalise(track_name).split()) > 1
                else {"track_name": track_name}
            )
            items, lrclib_available = search_lrclib_records(params)
            add_records(items)
        elif artist_name:
            items, lrclib_available = search_lrclib_records({"q": artist_name})
            add_records(items)

        # Genius используется для поиска кандидата по фрагменту; затем LRCLIB
        # подтверждает его по собственному временному текстовому ответу.
        if lyric_fragment and self._genius_token_available:
            resolved_genius = (
                genius_result
                if genius_result is not None
                else self.search(
                    lyric_fragment,
                    cancel_event=cancel_event,
                    force_lyric_search=True,
                    deadline=deadline,
                )
            )
            if cancel_event is not None and cancel_event.is_set():
                return None
            genius_candidates_count += len(
                (resolved_genius or {}).get("candidates", [])
            )
            for candidate in (resolved_genius or {}).get("candidates", [])[:3]:
                if cancel_event is not None and cancel_event.is_set():
                    return None
                title = _clean_genius_metadata(candidate.get("title") or "")
                artist = _clean_genius_metadata(candidate.get("artist") or "")
                sanitized_candidate = sanitize_track_metadata(title, artist)
                title = sanitized_candidate.canonical_title
                artist = sanitized_candidate.canonical_artist or artist
                if not title or not artist:
                    logger.info(
                        "[LRCLIB][LOOKUP][GENIUS_CANDIDATE_SKIPPED] "
                        "reason=empty_clean_metadata title_present=%s artist_present=%s",
                        bool(title),
                        bool(artist),
                    )
                    continue

                candidate_queries = (
                    {"track_name": title, "artist_name": artist},
                    {"track_name": title},
                    {"q": f"{title} {artist}"},
                )
                for params in candidate_queries:
                    if cancel_event is not None and cancel_event.is_set():
                        return None
                    if not lrclib_available:
                        break
                    candidate_records, can_continue = search_lrclib_records(params)
                    lrclib_available = can_continue
                    add_records(candidate_records)
                    query_words = _significant_lyric_words(lyric_fragment)
                    if any(
                        (
                            not require_lyrics
                            or (
                                self._plain_lyrics(item)
                                and not item.get("instrumental")
                            )
                        )
                        and _find_contiguous_lyric_match(
                            query_words,
                            _significant_lyric_words(self._plain_lyrics(item)),
                        )
                        is not None
                        for item in candidate_records
                    ):
                        break
                    if not can_continue:
                        break

        if not records and not (track_name or artist_name) and lrclib_available:
            items, _ = search_lrclib_records({"q": query})
            add_records(items)

        if cancel_event is not None and cancel_event.is_set():
            return None

        query_words = _significant_lyric_words(lyric_fragment or "")

        def rank_records(
            items: list[dict[str, Any]],
            *,
            title_query: str | None = track_name,
        ) -> list[tuple[float, dict[str, Any]]]:
            """Rank collected lyric records against the original query intent."""
            ranked_items: list[tuple[float, dict[str, Any]]] = []
            for record in items:
                lyrics = self._plain_lyrics(record)
                if require_lyrics and (not lyrics or record.get("instrumental")):
                    continue

                lyric_match = False
                if lyric_fragment:
                    lyric_match = (
                        _find_contiguous_lyric_match(
                            query_words,
                            _significant_lyric_words(lyrics),
                        )
                        is not None
                    )
                    if not lyric_match:
                        continue

                actual_title = str(
                    record.get("trackName") or record.get("name") or ""
                ).strip()
                actual_artist = str(record.get("artistName") or "").strip()
                actual_title = sanitize_track_metadata(
                    actual_title, actual_artist
                ).canonical_title
                title_score = (
                    SequenceMatcher(
                        None, _normalise(title_query), _normalise(actual_title)
                    ).ratio()
                    if title_query
                    else 1.0
                )
                artist_score = (
                    1.0
                    if not artist_name or _artists_compatible(artist_name, actual_artist)
                    else _artist_name_similarity(artist_name, actual_artist)
                )
                combined_query = bool(
                    title_query
                    and not artist_name
                    and len(_normalise(title_query).split()) > 1
                )
                if title_query and not combined_query and title_score < 0.72:
                    continue
                if artist_name and artist_score < 0.72:
                    continue

                if combined_query:
                    metadata_score = max(
                        title_score,
                        SequenceMatcher(
                            None,
                            _normalise(title_query),
                            _normalise(f"{actual_title} {actual_artist}"),
                        ).ratio(),
                        SequenceMatcher(
                            None,
                            _normalise(title_query),
                            _normalise(f"{actual_artist} {actual_title}"),
                        ).ratio(),
                    )
                    if metadata_score < 0.72:
                        continue
                elif title_query or artist_name:
                    score_parts = []
                    if title_query:
                        score_parts.append(title_score)
                    if artist_name:
                        score_parts.append(artist_score)
                    metadata_score = sum(score_parts) / len(score_parts)
                else:
                    normalized_query = _normalise(query)
                    metadata_score = max(
                        SequenceMatcher(
                            None,
                            normalized_query,
                            _normalise(f"{actual_title} {actual_artist}"),
                        ).ratio(),
                        SequenceMatcher(
                            None,
                            normalized_query,
                            _normalise(f"{actual_artist} {actual_title}"),
                        ).ratio(),
                    )
                    if not lyric_match and metadata_score < 0.72:
                        continue

                ranked_items.append(
                    (metadata_score + (1.0 if lyric_match else 0.0), record)
                )
            return ranked_items

        ranked = rank_records(records)
        if not ranked and (track_name or artist_name):
            fallback_query = (
                _clean_genius_metadata(
                    f"{track_name or ''} {artist_name or ''}".strip()
                )
                or track_name
                or artist_name
            )
            strict_q_query = (
                artist_name
                if not track_name
                else track_name
                if not artist_name and len(_normalise(track_name).split()) > 1
                else ""
            )
            fallback_query_is_new = normalize_text(fallback_query) != normalize_text(
                strict_q_query
            )
            if (
                fallback_query
                and fallback_query_is_new
                and lrclib_available
                and (cancel_event is None or not cancel_event.is_set())
            ):
                fallback_records, _can_continue = search_lrclib_records(
                    {"q": fallback_query}
                )
                add_records(fallback_records)
                fallback_track_name = _clean_genius_metadata(track_name) or track_name
                ranked = rank_records(
                    records,
                    title_query=fallback_track_name,
                )
                if ranked:
                    logger.info(
                        "[LRCLIB][LOOKUP][FUZZY_FALLBACK] query_fields=%s results=%s",
                        "track,artist"
                        if track_name and artist_name
                        else "track"
                        if track_name
                        else "artist",
                        len(ranked),
                    )

        if not ranked:
            genius_record = (
                verified_genius_record()
                or genius_title_record()
                or genius_short_fragment_record()
            )
            if genius_record is not None:
                return genius_record
            if require_lyrics and genius_candidates_without_lyrics:
                reason = "no_lyrics_available"
            elif not records and genius_candidates_count:
                reason = "genius_candidates_rejected"
            elif not records:
                reason = "no_search_results"
            elif require_lyrics and all(
                not self._plain_lyrics(item) or item.get("instrumental")
                for item in records
            ):
                reason = "no_lyrics_available"
            elif lyric_fragment:
                reason = "lyric_fragment_not_matched"
            else:
                reason = "metadata_below_confidence_threshold"
            logger.info(
                "[LRCLIB][LOOKUP][NO_MATCH] reason=%s records=%s "
                "genius_candidates=%s genius_rejected=%s require_lyrics=%s "
                "track_query=%s artist_query=%s lyric_fragment=%s",
                reason,
                len(records),
                genius_candidates_count,
                genius_candidates_rejected,
                require_lyrics,
                bool(track_name),
                bool(artist_name),
                bool(lyric_fragment),
            )
            return None

        # Разные LRCLIB ID и варианты записи фиттов могут описывать одну песню.
        # Объединяем такие записи до проверки неоднозначности.
        unique_ranked: list[tuple[float, dict[str, Any]]] = []
        for score, item in ranked:
            item_artist = str(item.get("artistName") or "")
            item_title = str(item.get("trackName") or item.get("name") or "")
            item_metadata = sanitize_track_metadata(item_title, item_artist)
            normalized_title = _normalise(item_metadata.canonical_title)
            duplicate_index = None
            item_lyrics = self._plain_lyrics(item)
            for index, (_existing_score, existing_item) in enumerate(unique_ranked):
                existing_artist = str(existing_item.get("artistName") or "")
                existing_title_raw = str(
                    existing_item.get("trackName") or existing_item.get("name") or ""
                )
                existing_metadata = sanitize_track_metadata(
                    existing_title_raw, existing_artist
                )
                existing_title = _normalise(existing_metadata.canonical_title)
                same_title_and_collaborator = bool(
                    normalized_title and existing_title
                    and normalized_title == existing_title
                    and _artists_compatible(item_artist, existing_artist)
                )
                existing_lyrics = self._plain_lyrics(existing_item)
                same_lyrics = bool(
                    item_lyrics and existing_lyrics
                    and SequenceMatcher(
                        None, _normalise(item_lyrics), _normalise(existing_lyrics)
                    ).ratio() >= 0.85
                )
                if same_title_and_collaborator or same_lyrics:
                    duplicate_index = index
                    break
            if duplicate_index is None:
                unique_ranked.append((score, item))
                continue
            previous_score, previous_item = unique_ranked[duplicate_index]
            selected_item = (
                item if _lyrics_payload_quality(item) > _lyrics_payload_quality(previous_item)
                else previous_item
            )
            unique_ranked[duplicate_index] = (max(score, previous_score), selected_item)
        ranked = unique_ranked
        ranked.sort(key=lambda item: item[0], reverse=True)
        if (
            len(ranked) > 1
            and ranked[0][0] - ranked[1][0] < 0.035
            and (
                _normalise(str(ranked[0][1].get("trackName") or ""))
                != _normalise(str(ranked[1][1].get("trackName") or ""))
                or _normalise(str(ranked[0][1].get("artistName") or ""))
                != _normalise(str(ranked[1][1].get("artistName") or ""))
            )
        ):
            logger.info(
                "[LRCLIB][LOOKUP][AMBIGUOUS] candidates=%s top_score=%.4f "
                "second_score=%.4f top_track_id=%s second_track_id=%s",
                len(ranked),
                ranked[0][0],
                ranked[1][0],
                ranked[0][1].get("id") or "-",
                ranked[1][1].get("id") or "-",
            )
            # A metadata ambiguity must be surfaced to the caller so it can
            # offer the user all distinct artists. A lyric fragment may still
            # provide independent verification and safely resolve the match.
            return verified_genius_record() if lyric_fragment else None

        record = ranked[0][1]
        record_id = record.get("id")
        if record_id is None:
            logger.info(
                "[LRCLIB][LOOKUP][REJECTED] reason=selected_record_missing_id "
                "candidate_count=%s",
                len(ranked),
            )
            return None

        lyrics_record = {
            "id": record_id,
            "trackName": str(record.get("trackName") or record.get("name") or ""),
            "artistName": str(record.get("artistName") or ""),
            "albumName": str(record.get("albumName") or ""),
            "duration": record.get("duration"),
            "instrumental": bool(record.get("instrumental")),
            "plainLyrics": record.get("plainLyrics"),
            "syncedLyrics": record.get("syncedLyrics"),
            "provider": "LRCLIB",
            "source_url": f"https://lrclib.net/api/get/{record_id}",
            "_query_terms": terms,
        }
        cache_status = "disabled"
        if self.cache is not None and self._plain_lyrics(lyrics_record):
            try:
                self.cache.set_lyrics_record(record_id, lyrics_record)
                cache_status = "stored"
            except Exception:
                cache_status = "write_failed"
                logger.warning("LRCLIB lyric cache write failed.", exc_info=True)
        logger.info(
            "[LRCLIB][LOOKUP][MATCH] track_id=%s title=%r artist=%r "
            "candidate_count=%s cache=%s lyrics_chars=%s",
            record_id,
            lyrics_record["trackName"],
            lyrics_record["artistName"],
            len(ranked),
            cache_status,
            len(self._plain_lyrics(lyrics_record)),
        )
        return lyrics_record
