"""Conservative multi-stage enrichment of music candidate artist metadata."""

from __future__ import annotations

import logging
import re
import threading
import time
from collections import Counter, defaultdict
from concurrent.futures import Executor
from typing import Any

from music.domain.metadata_sanitizer import (
    apply_sanitized_metadata,
    clean_artist_name,
    sanitize_track_metadata,
)
from music.domain.models.search_deadline import SearchDeadline
from music.domain.text_normalization import normalize_match_text
from music.ports.metadata_enrichment import TrackArtistLookupPort

logger = logging.getLogger("music.metadata_enrichment")


def select_ai_artist_for_title(title: str, resolution: Any) -> str | None:
    """Accept an AI artist only for a high-confidence exact-title resolution."""
    if not isinstance(resolution, dict):
        return None
    confidence = str(resolution.get("confidence") or "").strip().casefold()
    if confidence not in {"high", "высокая"}:
        return None
    resolved_title = str(resolution.get("title") or "").strip()
    if (
        not resolved_title
        or normalize_match_text(resolved_title)
        != normalize_match_text(title)
    ):
        return None
    artist = clean_artist_name(resolution.get("artist"))
    artist_key = normalize_match_text(artist or "")
    title_key = normalize_match_text(title)
    if (
        not artist
        or not title_key
        or artist_key == title_key
        or artist_key
        in {
            "unknown",
            "unknown artist",
            "none",
            "null",
            "n/a",
            "неизвестный исполнитель",
        }
    ):
        return None
    return artist

_OFFICIAL_CHANNEL_SUFFIX = re.compile(
    r"(?:[-—|]\s*topic|\s+official|\s*vevo)$",
    re.IGNORECASE,
)
_TEMPO_VERSIONS = {"speed_up", "slowed", "slowed_reverb", "nightcore"}
_DURATION_VERSIONS = {
    "original_or_unspecified",
    "live",
    "acoustic",
    "cover",
}


class TrackArtistEnricher:
    """Sanitize, reuse pool evidence, then optionally query lyrics catalogs."""

    def __init__(
        self,
        lookup: TrackArtistLookupPort | None = None,
        *,
        executor: Executor | None = None,
        external_lookup_timeout: float = 1.5,
    ) -> None:
        self._lookup = lookup
        self._executor = executor
        self._external_lookup_timeout = max(0.0, float(external_lookup_timeout))

    @staticmethod
    def _title_key(candidate: dict) -> str:
        return normalize_match_text(
            candidate.get("canonical_title") or candidate.get("title") or ""
        )

    @staticmethod
    def _artist_is_trusted(candidate: dict) -> bool:
        artist = clean_artist_name(
            candidate.get("canonical_artist") or candidate.get("artist")
        )
        return bool(
            artist
            and (
                candidate.get("artist_verified") is True
                or candidate.get("_catalog_confirmed") is True
                or str(candidate.get("identity_status") or "").casefold() == "confirmed"
                or candidate.get("artist_enriched_from")
                in {"official_channel", "consensus", "candidate_pool", "lyrics_catalog"}
            )
        )

    @staticmethod
    def _set_artist(candidate: dict, artist: str, source: str, *, verified: bool) -> None:
        cleaned = clean_artist_name(artist)
        if not cleaned:
            return
        candidate["raw_artist"] = cleaned
        candidate["canonical_artist"] = cleaned
        candidate["display_artist"] = cleaned
        candidate["artist"] = cleaned
        candidate["artist_verified"] = verified
        candidate["artist_enriched_from"] = source

    @staticmethod
    def _duration(value: object) -> float | None:
        if isinstance(value, bool):
            return None
        if isinstance(value, str) and ":" in value:
            try:
                parts = [float(part) for part in value.split(":")]
                duration = 0.0
                for part in parts:
                    duration = duration * 60.0 + part
            except (TypeError, ValueError, OverflowError):
                return None
        else:
            try:
                duration = float(value)
            except (TypeError, ValueError, OverflowError):
                return None
        if duration > 10_000:
            duration /= 1000.0
        return duration if duration > 0 else None

    def _enrich_official_channels(self, candidates: list[dict]) -> None:
        for item in candidates:
            current_artist = clean_artist_name(
                item.get("canonical_artist") or item.get("artist")
            )
            if current_artist and self._artist_is_trusted(item):
                continue
            channel = str(item.get("channel") or item.get("uploader") or "").strip()
            if not channel or not _OFFICIAL_CHANNEL_SUFFIX.search(channel):
                continue
            artist = clean_artist_name(channel)
            if artist:
                self._set_artist(item, artist, "official_channel", verified=True)

    def _enrich_from_consensus(
        self,
        candidates: list[dict],
        consensus: Any,
    ) -> None:
        if consensus is None:
            return
        if isinstance(consensus, dict):
            raw_consensus_title = consensus.get("title")
            raw_consensus_artist = consensus.get("artist")
        else:
            raw_consensus_title = getattr(consensus, "title", "")
            raw_consensus_artist = getattr(consensus, "artist", None)
        consensus_title = normalize_match_text(raw_consensus_title or "")
        consensus_artist = clean_artist_name(raw_consensus_artist)
        if not consensus_title or not consensus_artist:
            return
        for item in candidates:
            candidate_title = self._title_key(item)
            if candidate_title != consensus_title:
                raw_title = (
                    item.get("provider_title")
                    or item.get("display_title")
                    or item.get("title")
                    or ""
                )
                candidate_metadata = sanitize_track_metadata(
                    raw_title,
                    item.get("canonical_artist") or item.get("artist"),
                )
                candidate_title = normalize_match_text(
                    candidate_metadata.canonical_title
                )
            if candidate_title != consensus_title:
                continue
            current_artist = clean_artist_name(
                item.get("canonical_artist") or item.get("artist")
            )
            if (
                current_artist
                and current_artist.casefold() != consensus_artist.casefold()
                and self._artist_is_trusted(item)
            ):
                continue
            self._set_artist(item, consensus_artist, "consensus", verified=True)

    def _enrich_from_neighbours(self, candidates: list[dict]) -> None:
        votes: dict[str, Counter[str]] = defaultdict(Counter)
        display_names: dict[tuple[str, str], str] = {}
        for item in candidates:
            title_key = self._title_key(item)
            artist = clean_artist_name(
                item.get("canonical_artist") or item.get("artist")
            )
            if not title_key or not artist or not self._artist_is_trusted(item):
                continue
            artist_key = normalize_match_text(artist)
            votes[title_key][artist_key] += 1
            display_names[(title_key, artist_key)] = artist

        for item in candidates:
            title_key = self._title_key(item)
            current_artist = clean_artist_name(
                item.get("canonical_artist") or item.get("artist")
            )
            if not title_key or (current_artist and self._artist_is_trusted(item)):
                continue
            ranked = votes.get(title_key)
            if not ranked:
                continue
            leaders = ranked.most_common()
            if len(leaders) > 1:
                continue
            artist_key, count = leaders[0]
            if count < 1:
                continue
            artist = display_names[(title_key, artist_key)]
            self._set_artist(item, artist, "candidate_pool", verified=True)

    def _lookup_records(
        self,
        title: str,
        *,
        query_hint: str,
        cancel_event: threading.Event | None,
        deadline: SearchDeadline | None,
    ) -> list[dict]:
        if (
            self._lookup is None
            or self._executor is None
            or deadline is None
            or deadline.remaining_seconds() < 1.2
            or (cancel_event is not None and cancel_event.is_set())
            or self._external_lookup_timeout <= 0
        ):
            return []
        local_cancel = threading.Event()
        try:
            future = self._executor.submit(
                self._lookup.lookup_artist_candidates,
                title,
                query_hint=query_hint,
                limit=5,
                cancel_event=local_cancel,
            )
        except Exception:
            logger.debug(
                "[MUSIC][ARTIST_ENRICHMENT][LOOKUP_SUBMIT_FAILED] title=%r",
                title,
                exc_info=True,
            )
            return []
        timeout_at = min(
            deadline.expires_at,
            time.monotonic() + self._external_lookup_timeout,
        )
        try:
            while True:
                if cancel_event is not None and cancel_event.is_set():
                    local_cancel.set()
                    future.cancel()
                    return []
                remaining = timeout_at - time.monotonic()
                if remaining <= 0:
                    local_cancel.set()
                    future.cancel()
                    return []
                try:
                    result = future.result(timeout=min(0.1, remaining))
                    return result if isinstance(result, list) else []
                except TimeoutError:
                    continue
        except Exception:
            local_cancel.set()
            future.cancel()
            logger.debug(
                "[MUSIC][ARTIST_ENRICHMENT][LOOKUP_FAILED] title=%r",
                title,
                exc_info=True,
            )
            return []

    def _select_catalog_artist(
        self,
        candidate: dict,
        records: list[dict],
        *,
        query: str,
        lyric_query: bool,
    ) -> str | None:
        target_title = self._title_key(candidate)
        version = str(candidate.get("version_type") or "original_or_unspecified")
        candidate_duration = self._duration(candidate.get("duration"))
        query_key = normalize_match_text(query)
        relevant: list[dict] = []
        for record in records:
            if not isinstance(record, dict):
                continue
            artist = clean_artist_name(record.get("artist"))
            title = sanitize_track_metadata(
                record.get("canonical_title") or record.get("title"),
                artist,
                preserve_parsed_artist=False,
            ).canonical_title
            if not artist or normalize_match_text(title) != target_title:
                continue
            if lyric_query:
                lyrics = normalize_match_text(
                    record.get("lyrics")
                    or record.get("plainLyrics")
                    or record.get("syncedLyrics")
                    or ""
                )
                if not query_key or query_key not in lyrics:
                    continue
            elif version in _DURATION_VERSIONS:
                record_duration = self._duration(record.get("duration"))
                if (
                    candidate_duration is None
                    or record_duration is None
                    or abs(candidate_duration - record_duration) > 10.0
                ):
                    continue
            elif version not in _TEMPO_VERSIONS:
                continue
            relevant.append({**record, "artist": artist})

        if not relevant:
            return None
        counts = Counter(
            normalize_match_text(record["artist"]) for record in relevant
        )
        ranked = counts.most_common()
        if len(relevant) == 1:
            return relevant[0]["artist"]
        if len(ranked) > 1 and ranked[0][1] <= ranked[1][1]:
            return None
        artist = next(
            record["artist"]
            for record in relevant
            if normalize_match_text(record["artist"]) == ranked[0][0]
        )
        if ranked[0][1] < 2:
            return None
        if len(artist.split()) < 2 and len(artist) < 8:
            return None
        return artist

    def enrich_candidates(
        self,
        candidates: list[dict],
        *,
        query: str,
        expected: dict | None = None,
        consensus: Any = None,
        lyric_query: bool = False,
        allow_external_lookup: bool = False,
        cancel_event: threading.Event | None = None,
        deadline: SearchDeadline | None = None,
    ) -> list[dict]:
        """Enrich one candidate pool without changing provider identity or order."""
        if not isinstance(candidates, list):
            return []
        sanitized = [
            apply_sanitized_metadata(item)
            for item in candidates
            if isinstance(item, dict)
        ]
        if cancel_event is not None and cancel_event.is_set():
            return sanitized

        self._enrich_official_channels(sanitized)
        self._enrich_from_consensus(sanitized, consensus)
        self._enrich_from_neighbours(sanitized)

        if not allow_external_lookup or self._lookup is None:
            return [apply_sanitized_metadata(item) for item in sanitized]

        looked_up: dict[str, list[dict]] = {}
        for item in sanitized:
            if cancel_event is not None and cancel_event.is_set():
                break
            if self._artist_is_trusted(item):
                continue
            title = str(item.get("canonical_title") or "").strip()
            title_key = normalize_match_text(title)
            if not title or not title_key:
                continue
            if title_key not in looked_up:
                if len(looked_up) >= 3:
                    continue
                expected_artist = clean_artist_name(
                    (expected or {}).get("canonical_artist")
                    or (expected or {}).get("artist")
                )
                query_hint = (
                    f"{expected_artist} - {title}"
                    if expected_artist
                    else title
                )
                looked_up[title_key] = self._lookup_records(
                    title,
                    query_hint=query_hint,
                    cancel_event=cancel_event,
                    deadline=deadline,
                )
            artist = self._select_catalog_artist(
                item,
                looked_up[title_key],
                query=query,
                lyric_query=lyric_query,
            )
            if artist:
                self._set_artist(item, artist, "lyrics_catalog", verified=True)
        return [apply_sanitized_metadata(item) for item in sanitized]
