"""Candidate ranking and identity validation for the music search application."""

from __future__ import annotations

import threading
from dataclasses import dataclass
from typing import Any

from music.domain.identity import parse_explicit_artist_title

from music.application.candidate_identity import (
    CandidateIdentityDependencies,
    CandidateIdentityMatcher,
)


@dataclass(frozen=True)
class CandidateRankingDependencies:
    """Capabilities used to enrich, rank, and validate provider candidates."""

    normalise_provider_track_identity: Any
    resolve_flat_candidate_metadata: Any
    filter_unwanted_variants: Any
    rank_music_results: Any
    assess_music_candidate: Any
    normalize_match_text: Any
    transliterate_words: Any
    clean_provider_query_part: Any
    evaluate_candidate_identity: Any
    candidate_significant_title_word_count: Any


class CandidateRanking:
    """Rank raw provider results and apply explicit title/artist identity checks."""

    def __init__(self, dependencies: CandidateRankingDependencies) -> None:
        self._dependencies = dependencies
        self._identity = CandidateIdentityMatcher(
            CandidateIdentityDependencies(
                assess_music_candidate=dependencies.assess_music_candidate,
                clean_provider_query_part=dependencies.clean_provider_query_part,
                normalize_match_text=dependencies.normalize_match_text,
                transliterate_words=dependencies.transliterate_words,
            )
        )

    def rank_raw_candidates(
        self,
        raw_candidates: list[dict],
        query: str,
        *,
        expected: dict | None,
        max_results: int,
        cancel_event: threading.Event | None = None,
    ) -> list[dict]:
        """Enrich a bounded top-three sample, then rank the complete raw pool."""
        raw_candidates = [
            self._dependencies.normalise_provider_track_identity(item)
            for item in raw_candidates
        ]
        ranked = self._dependencies.rank_music_results(
            raw_candidates,
            query,
            expected=expected,
        )
        if expected and expected.get("title"):
            ranked = [
                item
                for item in ranked
                if self.candidate_title_matches(item, expected)
                and not self.candidate_has_explicit_artist_mismatch(
                    item,
                    str(expected.get("artist") or ""),
                )
            ]
        elif not expected:
            # Keep flat candidates with unknown artist metadata eligible for
            # top-three resolution even when the visible title is incomplete.
            ranked = [
                item
                for item in ranked
                if item.get("title_match")
                or (item.get("is_flat") and not item.get("artist"))
            ]
        top_candidates = self._dependencies.resolve_flat_candidate_metadata(
            ranked[:3],
            cancel_event=cancel_event,
        )
        enriched = top_candidates
        enriched_by_url = {
            str(item.get("url") or ""): item for item in enriched if item.get("url")
        }
        merge_fields = (
            "artist",
            "artist_verified",
            "uploader",
            "channel",
            "channel_id",
            "duration",
            "is_flat",
        )
        complete_pool = []
        for candidate in raw_candidates:
            item = dict(candidate)
            # Metadata resolution may return the provider's generic uploader
            # label ("SoundCloud") after the title already yielded a reliable
            # artist/title pair. Keep that parsed identity authoritative.
            parsed_identity = bool(item.get("provider_title"))
            parsed_artist = item.get("artist")
            parsed_title = item.get("title")
            extra = enriched_by_url.get(str(item.get("url") or ""))
            if extra:
                for field in merge_fields:
                    if extra.get(field) is not None:
                        item[field] = extra[field]
            if parsed_identity:
                item["artist"] = parsed_artist
                item["title"] = parsed_title
                item["artist_verified"] = False
            complete_pool.append(item)

        ranked = self._dependencies.rank_music_results(
            complete_pool,
            query,
            expected=expected,
        )
        if expected and expected.get("title"):
            verified = []
            expected_title = str(expected.get("title") or "")
            distinctive_title = (
                self._dependencies.candidate_significant_title_word_count(
                    {"title": expected_title}
                )
                >= 3
            )
            for item in ranked:
                verdict = self._dependencies.evaluate_candidate_identity(
                    item,
                    expected,
                    query=query,
                )
                if verdict.get("status") != "confirmed":
                    exact_title = self._dependencies.normalize_match_text(
                        item.get("title") or ""
                    ) == self._dependencies.normalize_match_text(expected_title)
                    if not (
                        exact_title
                        and distinctive_title
                        and verdict.get("reason")
                        in {"artist_metadata_missing", "title_mismatch"}
                    ):
                        continue
                    verdict = {
                        "status": "confirmed",
                        "reason": "exact_distinctive_title",
                    }
                item["identity_status"] = verdict["status"]
                item["identity_reason"] = verdict["reason"]
                verified.append(item)
            ranked = verified
        elif expected:
            ranked = self.filter_relevant_candidates(ranked, expected)
        else:
            ranked = [item for item in ranked if item.get("title_match")]
        ranked = self._dependencies.filter_unwanted_variants(ranked, query)
        return ranked[:max_results]

    def split_artist_title(self, query: str) -> dict[str, str] | None:
        """Parse explicit Artist — Title input without splitting hyphenated names."""
        parsed = parse_explicit_artist_title(query)
        return {"artist": parsed[0], "title": parsed[1]} if parsed else None

    def filter_relevant_candidates(
        self,
        tracks: list[dict],
        expected: dict[str, str] | None,
    ) -> list[dict]:
        """Filter tracks by the expected artist/title identity."""
        return self._identity.filter_relevant_candidates(tracks, expected)

    def candidate_significant_title_word_count(self, candidate: dict) -> int:
        """Count distinctive title words used for conservative identity checks."""
        return self._identity.candidate_significant_title_word_count(candidate)

    def candidate_title_overlap(self, track: dict, candidate: dict) -> float:
        """Measure normalized title overlap between a track and a query candidate."""
        return self._identity.candidate_title_overlap(track, candidate)

    def candidate_artist_in_title(self, artist: str, title: str) -> bool:
        """Check whether the provider title explicitly contains the expected artist."""
        return self._identity.candidate_artist_in_title(artist, title)

    def candidate_has_explicit_artist_mismatch(
        self,
        track: dict,
        expected_artist: str,
    ) -> bool:
        """Detect explicit artist metadata that contradicts the requested artist."""
        return self._identity.candidate_has_explicit_artist_mismatch(
            track, expected_artist
        )

    def candidate_title_matches(self, track: dict, candidate: dict) -> bool:
        """Check whether the provider title matches the requested song title."""
        return self._identity.candidate_title_matches(track, candidate)
