"""Structured-query identity corroboration using public music catalogues."""

from __future__ import annotations

import logging
import re
from typing import Callable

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
        if expected is None or deadline.expired():
            return candidates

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
