"""Structured-query identity corroboration using public music catalogues."""

from __future__ import annotations

import logging
import re
from typing import Callable

from music.domain.metadata_sanitizer import sanitize_track_metadata
from music.domain.models.search_deadline import SearchDeadline
from music.domain.models.track_identity import CanonicalTrack, TrackCandidate
from music.domain.results.provider_outcome import ProviderOutcome, ProviderStatus
from music.ports.track_catalog import TrackCatalog

logger = logging.getLogger("music.identity")


class TrackIdentityResolver:
    """Corroborate explicit artist/title candidates without guessing lyric fragments."""

    def __init__(
        self,
        catalogs: tuple[TrackCatalog, ...],
        *,
        normalize: Callable[[str], str],
    ) -> None:
        self._catalogs = catalogs
        self._normalize = normalize

    @staticmethod
    def _structured_query(query: str) -> tuple[str, str] | None:
        """Recognize only an explicit artist — title form; lyric fragments are skipped."""
        match = re.fullmatch(
            r"(.+?)\s+[-—–]\s+(.+)",
            " ".join(str(query or "").split()),
        )
        if not match or len(str(query or "").split()) > 8:
            return None
        artist, title = (part.strip() for part in match.groups())
        return (artist, title) if artist and title else None

    @staticmethod
    def _single_word_title_query(query: str) -> str | None:
        """Recognize a short title lookup without interpreting phrases as lyrics."""
        value = " ".join(str(query or "").split())
        if (
            len(value.split()) != 1
            or len(value) > 25
            or re.search(r"[-—–]", value)
            or value.casefold() in {
                "song",
                "music",
                "track",
                "audio",
                "песня",
                "песню",
                "трек",
                "музыка",
                "музыку",
            }
        ):
            return None
        return value or None

    def _resolve_single_word_title(
        self,
        query: str,
        candidates: list[dict],
        *,
        deadline: SearchDeadline,
    ) -> tuple[list[dict], bool]:
        """Seed exact-title hits and report whether a catalogue was unavailable."""
        expected_metadata = sanitize_track_metadata(
            query,
            preserve_parsed_artist=False,
        )
        expected_title = self._normalize(expected_metadata.canonical_title)
        catalog_items: list[TrackCandidate] = []
        catalog_degraded = False
        for catalog in self._catalogs:
            if deadline.expired():
                catalog_degraded = True
                break
            try:
                outcome: ProviderOutcome[TrackCandidate] = catalog.search(
                    f"{query} song",
                    limit=25,
                    deadline=deadline,
                )
            except Exception as exc:
                catalog_degraded = True
                logger.warning(
                    "[MUSIC][IDENTITY][CATALOG_ERROR] provider=%s error=%s",
                    getattr(catalog, "provider_name", "unknown"),
                    type(exc).__name__,
                )
                continue
            if outcome.status in {ProviderStatus.OK, ProviderStatus.PARTIAL}:
                catalog_items.extend(outcome.items)
                if outcome.status is ProviderStatus.PARTIAL:
                    catalog_degraded = True
            elif outcome.status not in {ProviderStatus.EMPTY, ProviderStatus.CANCELLED}:
                catalog_degraded = (
                    catalog_degraded
                    or str(getattr(outcome.status, "value", outcome.status)).casefold()
                    in {"timeout", "error", "rate_limited"}
                )
                logger.info(
                    "[MUSIC][IDENTITY][CATALOG_DEGRADED] provider=%s status=%s",
                    outcome.provider,
                    outcome.status.value,
                )

        exact_title_matches = []
        artist_matches_count = 0
        if expected_metadata.version_type == "original_or_unspecified":
            for item in catalog_items:
                if self._normalize(item.artist) == expected_title:
                    artist_matches_count += 1
                item_metadata = sanitize_track_metadata(
                    item.title,
                    preserve_parsed_artist=False,
                )
                if (
                    item_metadata.version_type == "original_or_unspecified"
                    and self._normalize(item_metadata.canonical_title)
                    == expected_title
                ):
                    exact_title_matches.append(item)

        # Do not hijack a clear artist query (e.g. "nirvana" with many tracks by
        # Nirvana) just because an unrelated track happens to share that name.
        if (
            artist_matches_count >= 3
            and artist_matches_count > len(exact_title_matches) * 2
            and not any(
                self._normalize(match.artist) == expected_title
                for match in exact_title_matches
            )
        ):
            return candidates, catalog_degraded

        if not exact_title_matches:
            return candidates, catalog_degraded

        seeded: list[dict] = []
        seen: set[tuple[str, str]] = set()
        for match in exact_title_matches:
            identity = (self._normalize(match.artist), self._normalize(match.title))
            if identity in seen:
                continue
            seen.add(identity)
            canonical = CanonicalTrack(
                artist=match.artist,
                title=match.title,
                confidence=0.90,
                isrc=match.isrc,
                album=match.album,
                duration_seconds=match.duration_seconds,
                explicit=match.explicit,
                provider_ids=(
                    ((match.provider, match.provider_track_id),)
                    if match.provider_track_id
                    else ()
                ),
            )
            candidate = {
                "artist": canonical.artist,
                "title": canonical.title,
                "_catalog_confirmed": True,
                "_single_word_title_match": True,
                "_canonical_identity": {
                    "artist": canonical.artist,
                    "title": canonical.title,
                    "confidence": canonical.confidence,
                    "isrc": canonical.isrc,
                    "album": canonical.album,
                    "duration_seconds": canonical.duration_seconds,
                    "explicit": canonical.explicit,
                    "provider_ids": canonical.provider_ids,
                },
            }
            if canonical.duration_seconds is not None:
                candidate["duration"] = canonical.duration_seconds
            seeded.append(candidate)
            if len(seeded) >= 3:
                break

        if seeded:
            logger.info(
                "[MUSIC][IDENTITY][SINGLE_WORD_TITLE_CONFIRMED] "
                "query=%s provider_count=%s candidates=%s",
                query,
                len(self._catalogs),
                len(seeded),
            )
            return seeded, catalog_degraded
        return candidates, catalog_degraded

    def resolve_single_word_title_with_status(
        self,
        query: str,
        candidates: list[dict],
        *,
        deadline: SearchDeadline,
    ) -> tuple[list[dict], bool]:
        """Resolve a one-word title and expose catalogue timeout/error state."""
        single_word_title = self._single_word_title_query(query)
        if single_word_title is None or deadline.expired():
            return candidates, False
        return self._resolve_single_word_title(
            single_word_title,
            candidates,
            deadline=deadline,
        )

    def resolve_candidates(
        self,
        query: str,
        candidates: list[dict],
        *,
        deadline: SearchDeadline,
    ) -> list[dict]:
        """Attach catalogue evidence to explicit-query candidates when exact metadata agrees.

        A catalogue miss or outage never discards existing lyric-provider candidates.
        """
        expected = self._structured_query(query)
        if deadline.expired():
            return candidates
        if expected is None:
            single_word_title = self._single_word_title_query(query)
            if single_word_title is None:
                return candidates
            resolved, _catalog_degraded = self._resolve_single_word_title(
                single_word_title,
                candidates,
                deadline=deadline,
            )
            return resolved

        expected_artist, expected_title = map(self._normalize, expected)
        if not expected_artist or not expected_title:
            return candidates

        catalog_items: list[TrackCandidate] = []
        for catalog in self._catalogs:
            if deadline.expired():
                break
            try:
                outcome: ProviderOutcome[TrackCandidate] = catalog.search(
                    f"{expected[0]} {expected[1]}",
                    limit=10,
                    deadline=deadline,
                )
            except Exception as exc:
                logger.warning(
                    "[MUSIC][IDENTITY][CATALOG_ERROR] provider=%s error=%s",
                    getattr(catalog, "provider_name", "unknown"),
                    type(exc).__name__,
                )
                continue
            if outcome.status in {ProviderStatus.OK, ProviderStatus.PARTIAL}:
                catalog_items.extend(outcome.items)
            elif outcome.status not in {ProviderStatus.EMPTY, ProviderStatus.CANCELLED}:
                logger.info(
                    "[MUSIC][IDENTITY][CATALOG_DEGRADED] provider=%s status=%s",
                    outcome.provider,
                    outcome.status.value,
                )

        matching_catalog = [
            item
            for item in catalog_items
            if self._normalize(item.artist) == expected_artist
            and self._normalize(item.title) == expected_title
        ]
        if not matching_catalog:
            return candidates

        enriched: list[dict] = []
        for candidate in candidates:
            if not isinstance(candidate, dict):
                continue
            artist = self._normalize(str(candidate.get("artist") or ""))
            title = self._normalize(str(candidate.get("title") or ""))
            matches = [
                item
                for item in matching_catalog
                if self._normalize(item.artist) == artist
                and self._normalize(item.title) == title
            ]
            if not matches:
                continue
            match = matches[0]
            canonical = CanonicalTrack(
                artist=match.artist,
                title=match.title,
                confidence=0.90,
                isrc=match.isrc,
                album=match.album,
                duration_seconds=match.duration_seconds,
                explicit=match.explicit,
                provider_ids=(
                    ((match.provider, match.provider_track_id),)
                    if match.provider_track_id
                    else ()
                ),
            )
            item = dict(candidate)
            item["artist"] = canonical.artist
            item["title"] = canonical.title
            item["_canonical_identity"] = {
                "artist": canonical.artist,
                "title": canonical.title,
                "confidence": canonical.confidence,
                "isrc": canonical.isrc,
                "album": canonical.album,
                "duration_seconds": canonical.duration_seconds,
                "explicit": canonical.explicit,
                "provider_ids": canonical.provider_ids,
            }
            item["_catalog_confirmed"] = True
            enriched.append(item)

        if enriched:
            logger.info(
                "[MUSIC][IDENTITY][CATALOG_CONFIRMED] provider_count=%s "
                "input_candidates=%s confirmed_candidates=%s",
                len(self._catalogs),
                len(candidates),
                len(enriched),
            )
            return enriched

        # For an explicit artist/title query, a confirmed catalogue result is
        # itself a valid search seed. Do not pass contradictory lyric candidates
        # to audio providers when the catalogue can supply the requested identity.
        catalog_candidates: list[dict] = []
        seen: set[tuple[str, str]] = set()
        for match in matching_catalog:
            key = (self._normalize(match.artist), self._normalize(match.title))
            if key in seen:
                continue
            seen.add(key)
            canonical = CanonicalTrack(
                artist=match.artist,
                title=match.title,
                confidence=0.90,
                isrc=match.isrc,
                album=match.album,
                duration_seconds=match.duration_seconds,
                explicit=match.explicit,
                provider_ids=(
                    ((match.provider, match.provider_track_id),)
                    if match.provider_track_id
                    else ()
                ),
            )
            catalog_candidate = {
                "artist": canonical.artist,
                "title": canonical.title,
                "_catalog_confirmed": True,
                "_canonical_identity": {
                    "artist": canonical.artist,
                    "title": canonical.title,
                    "confidence": canonical.confidence,
                    "isrc": canonical.isrc,
                    "album": canonical.album,
                    "duration_seconds": canonical.duration_seconds,
                    "explicit": canonical.explicit,
                    "provider_ids": canonical.provider_ids,
                },
            }
            if canonical.duration_seconds is not None:
                catalog_candidate["duration"] = canonical.duration_seconds
            catalog_candidates.append(catalog_candidate)
            if len(catalog_candidates) >= 3:
                break

        if catalog_candidates:
            logger.info(
                "[MUSIC][IDENTITY][CATALOG_SEEDED] provider_count=%s "
                "input_candidates=%s catalog_candidates=%s",
                len(self._catalogs),
                len(candidates),
                len(catalog_candidates),
            )
            return catalog_candidates
        return candidates
