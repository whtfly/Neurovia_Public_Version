"""Focused Genius candidate search operations."""

import logging
import re
import time
import threading
from difflib import SequenceMatcher
from typing import Any
from music.application.search_intent import clean_music_clue
from music.domain.lyrics_matching import _normalise
from music.domain.text_normalization import transliterate_words

logger = logging.getLogger("music.lyrics")


class LyricsGeniusCandidateSearchMixin:
    """Own query normalization and individual Genius search strategies."""

    def _clean_query(self, query: str) -> str:
        """Удаляет формулировку запроса, сохраняя слова самого фрагмента песни."""
        query = clean_music_clue(query)
        query = re.sub(r"[^\w\s]", " ", query, flags=re.UNICODE)
        return " ".join(query.split()[:20])

    @staticmethod
    def _explicit_track_candidate_matches(
        candidate: dict[str, str],
        expected: dict[str, str],
    ) -> bool:
        """Keep explicit Artist - Title results matching either identity field."""

        def comparable(value: object) -> str:
            normalized = _normalise(str(value or ""))
            normalized = " ".join(re.sub(r"[^\w\s]", " ", normalized).split())
            return transliterate_words(normalized)

        for field in ("artist", "title"):
            wanted = comparable(expected.get(field))
            actual = comparable(candidate.get(field))
            if not wanted or not actual:
                continue
            if (
                wanted == actual
                or SequenceMatcher(None, wanted, actual).ratio() >= 0.88
            ):
                return True
        return False

    def _search_lyric_fragment(
        self,
        genius: Any,
        query: str,
        cancel_event: threading.Event | None = None,
        deadline: float | None = None,
        outcome_recorder=None,
    ) -> list[dict[str, str]]:
        """Ищет именно по фрагменту текста, а не трактует его как название."""
        if len(query.split()) < 2:
            return []
        if deadline is not None and time.monotonic() >= deadline:
            return []

        try:
            response = self._call_genius(
                getattr(genius, "search_lyrics", None),
                query,
                per_page=10,
                cancel_event=cancel_event,
                deadline=deadline,
                outcome_recorder=outcome_recorder,
            )
            return self._collect_hits(response) if response else []
        except Exception as exc:
            status_code = getattr(exc, "status_code", None)
            error_type = getattr(exc, "error_type", None) or type(exc).__name__
            logger.debug(
                "Genius lyric search не сработал. query_len=%s status_code=%s error_type=%s",
                len(query),
                status_code if status_code is not None else "-",
                error_type,
            )
            return []

    def _search_artist_tracks(
        self,
        genius: Any,
        query: str,
        cancel_event: threading.Event | None = None,
        deadline: float | None = None,
        outcome_recorder=None,
    ) -> tuple[str | None, list[dict[str, str]]]:
        """Если пользователь назвал исполнителя, получает его популярные треки."""
        try:
            response = self._call_genius(
                getattr(genius, "search_all", None),
                query,
                per_page=5,
                cancel_event=cancel_event,
                deadline=deadline,
                outcome_recorder=outcome_recorder,
            )
            if not isinstance(response, dict):
                return None, []
        except Exception as exc:
            status_code = getattr(exc, "status_code", None)
            error_type = getattr(exc, "error_type", None) or type(exc).__name__
            logger.debug(
                "Genius artist lookup не сработал. query_len=%s "
                "status_code=%s error_type=%s",
                len(query),
                status_code if status_code is not None else "-",
                error_type,
            )
            return None, []

        exact_artist = None
        query_norm = _normalise(query)

        sections = response.get("sections")
        if not isinstance(sections, (list, tuple)):
            return None, []

        for section in sections:
            if not isinstance(section, dict) or section.get("type") != "artist":
                continue

            hits = section.get("hits")
            if not isinstance(hits, (list, tuple)):
                continue
            for hit in hits:
                if not isinstance(hit, dict):
                    continue
                artist_data = hit.get("result")
                if not isinstance(artist_data, dict):
                    continue
                name = artist_data.get("name")
                artist_id = artist_data.get("id")

                if not isinstance(name, str) or not name.strip() or not artist_id:
                    continue

                name_norm = _normalise(name)
                similarity = SequenceMatcher(
                    None,
                    query_norm,
                    name_norm,
                ).ratio()

                if name_norm == query_norm or similarity >= 0.88:
                    exact_artist = (name, artist_id)
                    break

            if exact_artist:
                break

        if not exact_artist:
            return None, []

        artist_name, artist_id = exact_artist

        try:
            tracks_response = self._call_genius(
                getattr(genius, "artist_songs", None),
                artist_id=artist_id,
                sort="popularity",
                per_page=10,
                page=1,
                cancel_event=cancel_event,
                deadline=deadline,
                outcome_recorder=outcome_recorder,
            )
            if not isinstance(tracks_response, dict):
                return artist_name, []
            songs = tracks_response.get("songs")
            if not isinstance(songs, (list, tuple)):
                return artist_name, []
            tracks = [candidate for raw in songs if (candidate := self._candidate(raw))]
            return artist_name, tracks
        except Exception:
            logger.debug(
                "Не удалось получить каталог исполнителя %s.",
                artist_name,
                exc_info=True,
            )
            return artist_name, []
