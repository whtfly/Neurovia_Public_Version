"""Collect and rank distinct lyric records from available providers."""

import logging
import threading
import time
from difflib import SequenceMatcher
from typing import Any
from music.domain.identity import _genius_lyrics_record_id, parse_provider_track_title
from music.domain.models.search_deadline import SearchDeadline
from music.domain.verification import clean_genius_lyrics
from music.application.lyrics_constants import LYRICS_SEARCH_TIMEOUT_SECONDS
from music.domain.lyrics_matching import (
    _clean_genius_metadata,
    _lyrics_payload_quality,
    _normalise,
)
from music.domain.text_normalization import normalize_text

logger = logging.getLogger("music.lyrics")


class LyricsCandidateLookupMixin:
    """Collect and rank distinct lyric candidates without owning provider state."""

    @staticmethod
    def _candidate(result: Any) -> dict[str, str] | None:
        """Преобразует результат Genius в безопасные метаданные."""
        if not isinstance(result, dict):
            return None
        artist_data = result.get("primary_artist")
        if not isinstance(artist_data, dict):
            artist_data = {}
        artist = artist_data.get("name") or result.get("artist")
        title = result.get("title")
        url = result.get("url")

        if not artist or not title:
            return None

        return {
            "artist": str(artist),
            "title": str(title),
            "url": str(url or ""),
        }

    @classmethod
    def _collect_hits(cls, response: dict[str, Any] | None) -> list[dict[str, str]]:
        candidates: list[dict[str, str]] = []
        if not isinstance(response, dict):
            return candidates

        # Genius responses are external input. Ignore malformed containers and
        # individual records without discarding valid siblings in the same page.
        sections = response.get("sections")
        if isinstance(sections, (list, tuple)):
            for section in sections:
                if not isinstance(section, dict):
                    continue
                hits = section.get("hits")
                if not isinstance(hits, (list, tuple)):
                    continue
                for hit in hits:
                    if not isinstance(hit, dict):
                        continue
                    result = hit.get("result")
                    if not isinstance(result, dict):
                        continue
                    candidate = cls._candidate(result)
                    if candidate:
                        candidates.append(candidate)

        # search_songs/search sometimes return hits at the top level.
        hits = response.get("hits")
        if isinstance(hits, (list, tuple)):
            for hit in hits:
                if not isinstance(hit, dict):
                    continue
                result = hit.get("result")
                if not isinstance(result, dict):
                    continue
                candidate = cls._candidate(result)
                if candidate:
                    candidates.append(candidate)

        return candidates

    @staticmethod
    def _deduplicate(
        candidates: list[dict[str, str]],
        limit: int = 12,
    ) -> list[dict[str, str]]:
        seen = set()
        result = []

        for item in candidates:
            key = (
                _normalise(item["artist"]),
                _normalise(item["title"]),
            )
            if key in seen:
                continue
            seen.add(key)
            result.append(item)
            if len(result) >= limit:
                break

        return result

    def find_lyrics_candidates(
        self,
        query: str,
        limit: int = 5,
        *,
        cancel_event: threading.Event | None = None,
    ) -> list[tuple[str, str, str, dict[str, Any]]]:
        """Find candidates while sharing one deadline across every provider stage."""
        deadline = SearchDeadline(time.monotonic() + LYRICS_SEARCH_TIMEOUT_SECONDS)
        return self._find_lyrics_candidates_uncached(
            query, limit, cancel_event=cancel_event, deadline=deadline
        )

    def _find_lyrics_candidates_uncached(
        self,
        query: str,
        limit: int = 5,
        *,
        cancel_event: threading.Event | None = None,
        deadline: SearchDeadline | None = None,
    ) -> list[tuple[str, str, str, dict[str, Any]]]:
        """Returns distinct high-confidence artist/title matches with lyric records."""
        if (
            not isinstance(limit, int)
            or isinstance(limit, bool)
            or limit < 1
            or cancel_event is not None
            and cancel_event.is_set()
        ):
            return []
        limit = min(limit, 5)

        # This method is called only after the normal lookup reported ambiguity.
        # Keep simple title queries deterministic and avoid spending another Groq
        # classification request on the same user input.
        raw_query = " ".join((query or "").split())
        artist_name, track_name = parse_provider_track_title(raw_query)
        if not artist_name:
            track_name, artist_name = raw_query, None
        terms = {
            "track_name": track_name or None,
            "artist_name": artist_name or None,
            "lyric_fragment": None,
        }
        if not track_name and not artist_name:
            return []

        unique: dict[
            tuple[str, str],
            tuple[float, str, str, str, dict[str, Any]],
        ] = {}

        def add_candidate(
            score: float,
            artist: str,
            title: str,
            source: str,
            record: dict[str, Any],
        ) -> None:
            """Deduplicate one candidate and retain its strongest verified record."""
            if score < 0.85 or not artist or not title:
                return
            key = (_normalise(artist), _normalise(title))
            previous = unique.get(key)
            quality = _lyrics_payload_quality(record)
            if (
                previous is None
                or quality > _lyrics_payload_quality(previous[4])
                or (
                    quality == _lyrics_payload_quality(previous[4])
                    and score > previous[0]
                )
            ):
                unique[key] = (score, artist, title, source, record)

        if track_name and artist_name:
            lrclib_params = {"track_name": track_name, "artist_name": artist_name}
        elif track_name:
            lrclib_params = (
                {"q": track_name}
                if len(_normalise(track_name).split()) > 1
                else {"track_name": track_name}
            )
        else:
            lrclib_params = {"q": artist_name or ""}

        lrclib_outcome = self._lrclib_search_outcome(
            lrclib_params,
            cancel_event=cancel_event,
            deadline=deadline,
        )
        lrclib_records = [
            item for item in lrclib_outcome.items if isinstance(item, dict)
        ]
        lrclib_can_fallback = lrclib_outcome.status.value in {
            "ok",
            "partial",
            "empty",
        }

        def process_lrclib_records(
            items: list[dict[str, Any]],
            *,
            title_query: str | None = track_name,
        ) -> None:
            """Filter and merge LRCLIB records for the requested song."""
            for item in items:
                if cancel_event is not None and cancel_event.is_set():
                    return
                artist = str(item.get("artistName") or "").strip()
                title = str(item.get("trackName") or item.get("name") or "").strip()
                lyrics = self._plain_lyrics(item)
                if not artist or not title or not lyrics or item.get("instrumental"):
                    continue
                title_score = (
                    SequenceMatcher(
                        None, _normalise(title_query), _normalise(title)
                    ).ratio()
                    if title_query
                    else 1.0
                )
                artist_score = (
                    SequenceMatcher(
                        None, _normalise(artist_name), _normalise(artist)
                    ).ratio()
                    if artist_name
                    else 1.0
                )
                score_parts = []
                if track_name:
                    score_parts.append(title_score)
                if artist_name:
                    score_parts.append(artist_score)
                score = sum(score_parts) / len(score_parts) if score_parts else 0.0
                if (track_name and title_score < 0.85) or (
                    artist_name and artist_score < 0.85
                ):
                    continue
                record_id = item.get("id")
                if record_id is None:
                    continue
                record = {
                    "id": record_id,
                    "trackName": title,
                    "artistName": artist,
                    "albumName": str(item.get("albumName") or ""),
                    "duration": item.get("duration"),
                    "instrumental": False,
                    "plainLyrics": item.get("plainLyrics"),
                    "syncedLyrics": item.get("syncedLyrics"),
                    "provider": "LRCLIB",
                    "source_url": f"https://lrclib.net/api/get/{record_id}",
                    "_query_terms": terms,
                }
                if self.cache is not None:
                    try:
                        self.cache.set_lyrics_record(record_id, record)
                    except Exception:
                        logger.warning(
                            "LRCLIB candidate cache write failed.",
                            exc_info=True,
                        )
                add_candidate(score, artist, title, "LRCLIB", record)

        process_lrclib_records(lrclib_records)
        if (
            not unique
            and lrclib_can_fallback
            and (track_name or artist_name)
            and (cancel_event is None or not cancel_event.is_set())
        ):
            fallback_query = (
                _clean_genius_metadata(
                    " ".join(part for part in (track_name, artist_name) if part)
                )
                or track_name
                or artist_name
            )
            strict_q = str(lrclib_params.get("q") or "").strip()
            if fallback_query and normalize_text(fallback_query) != normalize_text(
                strict_q
            ):
                fallback_outcome = self._lrclib_search_outcome(
                    {"q": fallback_query},
                    cancel_event=cancel_event,
                    deadline=deadline,
                )
                fallback_records = [
                    item
                    for item in fallback_outcome.items
                    if isinstance(item, dict)
                ]
                fallback_track_name = _clean_genius_metadata(track_name) or track_name
                process_lrclib_records(
                    fallback_records,
                    title_query=fallback_track_name,
                )
        if (
            track_name
            and self._genius_token_available
            and len(unique) < limit
            and (cancel_event is None or not cancel_event.is_set())
        ):
            # One overall deadline covers Genius candidate discovery and
            # subsequent per-candidate lyric fetches.
            genius_query = (
                f"{artist_name} - {track_name}" if artist_name else track_name
            )
            # Search and subsequent per-candidate lyric fetches share one budget.
            # Starting a fresh deadline after search_outcome could double this
            # fallback stage from 30 to 60 seconds.
            genius_deadline = deadline or SearchDeadline(
                time.monotonic() + LYRICS_SEARCH_TIMEOUT_SECONDS
            )
            genius_outcome = self.search_outcome(
                genius_query,
                cancel_event=cancel_event,
                deadline=genius_deadline,
            )
            raw_candidates = list(genius_outcome.items)
            if genius_outcome.status.value not in {"ok", "partial", "empty"}:
                logger.info(
                    "[LYRICS][CANDIDATES][GENIUS_DEGRADED] status=%s error_type=%s",
                    genius_outcome.status.value,
                    genius_outcome.error_type or "none",
                )
            ranked_genius: dict[tuple[str, str], tuple[float, dict[str, Any]]] = {}
            for candidate in raw_candidates[:10]:
                title = _clean_genius_metadata(candidate.get("title") or "")
                artist = _clean_genius_metadata(candidate.get("artist") or "")
                if not title or not artist:
                    continue
                title_score = SequenceMatcher(
                    None, _normalise(track_name), _normalise(title)
                ).ratio()
                artist_score = (
                    SequenceMatcher(
                        None, _normalise(artist_name), _normalise(artist)
                    ).ratio()
                    if artist_name
                    else 1.0
                )
                score = (title_score + artist_score) / 2 if artist_name else title_score
                if (
                    score < 0.85
                    or title_score < 0.85
                    or (artist_name and artist_score < 0.85)
                ):
                    continue
                key = (_normalise(artist), _normalise(title))
                previous = ranked_genius.get(key)
                cleaned = {**candidate, "artist": artist, "title": title}
                if (
                    previous is None
                    or score > previous[0]
                    or (
                        score == previous[0]
                        and _lyrics_payload_quality(cleaned)
                        > _lyrics_payload_quality(previous[1])
                    )
                ):
                    ranked_genius[key] = (score, cleaned)

            genius = None
            try:
                for key, (score, candidate) in ranked_genius.items():
                    if cancel_event is not None and cancel_event.is_set():
                        return []
                    if time.monotonic() >= genius_deadline.expires_at:
                        break
                    if key in unique:
                        continue
                    if genius is None:
                        genius = self._create_genius_client(deadline=genius_deadline)
                    try:
                        song = self._call_genius(
                            genius.search_song,
                            candidate["title"],
                            candidate["artist"],
                            cancel_event=cancel_event,
                            deadline=genius_deadline.expires_at,
                        )
                    except Exception:
                        logger.warning(
                            "Genius candidate lookup failed for %r by %r.",
                            candidate["title"],
                            candidate["artist"],
                            exc_info=True,
                        )
                        continue
                    lyrics = clean_genius_lyrics(
                        getattr(song, "lyrics", "") if song else ""
                    )
                    if not isinstance(lyrics, str) or not lyrics.strip():
                        continue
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
                    if self.cache is not None:
                        try:
                            self.cache.set_lyrics_record(record_id, record)
                        except Exception:
                            logger.warning(
                                "Genius candidate cache write failed.",
                                exc_info=True,
                            )
                    add_candidate(
                        score,
                        candidate["artist"],
                        candidate["title"],
                        "GENIUS",
                        record,
                    )
                    if len(unique) >= limit:
                        break
            except Exception:
                logger.warning(
                    "Genius candidate search failed for query=%r.",
                    query,
                    exc_info=True,
                )
            finally:
                self._close_genius_session(genius)

        ordered = sorted(
            unique.values(),
            key=lambda item: (item[0], _lyrics_payload_quality(item[4])),
            reverse=True,
        )
        return [
            (artist, title, source, record)
            for _score, artist, title, source, record in ordered[:limit]
        ]
