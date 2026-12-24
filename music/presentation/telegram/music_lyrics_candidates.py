"""Verified Genius lyric candidate adaptation for Telegram workflows."""

from __future__ import annotations

import logging
import math
from collections.abc import Callable, Mapping

from music.domain.identity import _genius_lyrics_record_id
from music.presentation.telegram.session import MusicSearchSession


def find_verified_genius_lyric_candidates(
    lyrics_service,
    query: str,
    session: MusicSearchSession,
    *,
    format_music_clues_context: Callable[[list[str]], str],
    logger: logging.Logger,
) -> list[tuple[str, str, str, dict]]:
    """Convert verified Genius search hits into selectable lyric records.

    Provider search and record-cache persistence remain behind the injected
    lyrics service. Only sufficiently verified records with complete identity
    are exposed to the Telegram selection workflow.
    """
    search_method = getattr(lyrics_service, "search", None)
    if not callable(search_method):
        return []

    result = search_method(
        query,
        context=format_music_clues_context(session.clues[:-1]),
        cancel_event=getattr(session, "cancel_event", None),
        force_lyric_search=True,
    )
    if not isinstance(result, dict):
        return []

    raw_candidates = result.get("candidates")
    if not isinstance(raw_candidates, (list, tuple)):
        return []

    candidates = []
    # Malformed provider entries must not consume the selectable-candidate quota.
    # Bound the raw scan independently to keep presentation work predictable.
    for item in raw_candidates[:50]:
        if len(candidates) >= 5:
            break
        if not isinstance(item, Mapping):
            continue
        try:
            raw_score = item.get("_match_score")
            if isinstance(raw_score, bool):
                continue
            score = float(raw_score or 0.0)
        except (TypeError, ValueError, OverflowError):
            continue
        lyrics = item.get("_verified_lyrics")
        artist = str(item.get("artist") or "").strip()
        title = str(item.get("title") or "").strip()
        if (
            not math.isfinite(score)
            or score < 0.60
            or not isinstance(lyrics, str)
            or not lyrics.strip()
            or not artist
            or not title
        ):
            continue

        source_url = str(item.get("url") or "")
        record_id = _genius_lyrics_record_id(artist, title, source_url)
        record = {
            "id": record_id,
            "trackName": title,
            "artistName": artist,
            "plainLyrics": lyrics,
            "provider": "GENIUS",
            "source_url": source_url,
            "_match_score": score,
            "_query_terms": {"lyric_fragment": query},
        }
        lyrics_cache = getattr(lyrics_service, "cache", None)
        if lyrics_cache is not None:
            try:
                lyrics_cache.set_lyrics_record(record_id, record)
            except Exception:
                logger.warning(
                    "[MUSIC][LYRICS][GENIUS_CACHE_WRITE_FAILED] track_id=%s session=%s",
                    record_id,
                    session.session_id,
                    exc_info=True,
                )
        candidates.append((artist, title, "GENIUS", record))

    return candidates
