"""Artist and title identity matching for provider candidates."""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any

from music.domain.identity_matching import (
    title_identity_variants,
    title_versions_compatible,
)
from music.domain.text_normalization import transliterate_phonetic_ru_en


@dataclass(frozen=True)
class CandidateIdentityDependencies:
    """Pure text and scoring capabilities for candidate identity checks."""

    assess_music_candidate: Any
    clean_provider_query_part: Any
    normalize_match_text: Any
    transliterate_words: Any
    normalise_provider_track_identity: Any = None
    evaluate_candidate_identity: Any = None


class CandidateIdentityMatcher:
    """Apply title and artist identity rules independently of provider orchestration."""

    def __init__(self, dependencies: CandidateIdentityDependencies) -> None:
        self._dependencies = dependencies

    def confirm_uncertain_direct_result(
        self,
        item: dict,
        lyric_candidates: list[dict],
    ) -> bool:
        """Confirm a direct lyric hit against an independently verified identity."""
        normalise = self._dependencies.normalise_provider_track_identity
        evaluate = self._dependencies.evaluate_candidate_identity
        if not callable(normalise) or not callable(evaluate):
            return False
        identity_track = normalise(item)
        if str(identity_track.get("artist") or "").strip().casefold() in {
            "youtube",
            "soundcloud",
            "vk",
        } and not identity_track.get("provider_title"):
            identity_track["artist"] = None

        for candidate in lyric_candidates[:5]:
            if not isinstance(candidate, dict):
                continue
            clean_artist = self._dependencies.clean_provider_query_part(
                str(candidate.get("artist") or "")
            )
            clean_title = self._dependencies.clean_provider_query_part(
                str(candidate.get("title") or "")
            )
            if not clean_title:
                continue
            expected = {"artist": clean_artist, "title": clean_title}
            verdict = evaluate(
                identity_track,
                expected,
                query=f"{clean_artist} {clean_title}".strip(),
            )
            exact_title = self._dependencies.normalize_match_text(
                identity_track.get("title") or ""
            ) == self._dependencies.normalize_match_text(clean_title)
            if verdict.get("status") == "confirmed":
                item["identity_status"] = "confirmed"
                item["identity_reason"] = (
                    verdict.get("reason") or "lyric_candidate_match"
                )
                item["matched_song"] = f"{clean_artist} — {clean_title}".strip(" —")
                if identity_track.get("provider_title"):
                    item["provider_title"] = item.get("title")
                    item["title"] = identity_track.get("title")
                    item["artist"] = identity_track.get("artist")
                return True
            if (
                exact_title
                and verdict.get("status") == "uncertain"
                and verdict.get("reason")
                in {"artist_metadata_missing", "title_mismatch"}
                and self.candidate_significant_title_word_count(
                    {"title": clean_title}
                )
                >= 3
            ):
                item["identity_status"] = "confirmed"
                item["identity_reason"] = "exact_distinctive_title"
                item["matched_song"] = f"{clean_artist} — {clean_title}".strip(" —")
                if identity_track.get("provider_title"):
                    item["provider_title"] = item.get("title")
                    item["title"] = identity_track.get("title")
                    item["artist"] = identity_track.get("artist")
                return True
        return False

    def filter_relevant_candidates(
        self,
        tracks: list[dict],
        expected: dict[str, str] | None,
    ) -> list[dict]:
        """Filter title and explicit artist contradictions only for parsed intent."""
        if not expected:
            return tracks
        if not expected.get("title"):
            # Artist-only queries need positive identity evidence. A provider
            # may omit artist metadata, but then the requested artist must be
            # present in the displayed title instead.
            expected_artist = str(expected.get("artist") or "")
            if not expected_artist:
                return [track for track in tracks if isinstance(track, dict)]
            return [
                track
                for track in tracks
                if isinstance(track, dict)
                and not self.candidate_has_explicit_artist_mismatch(
                    track, expected_artist
                )
                and (
                    self._dependencies.assess_music_candidate(
                        track, {"artist": expected_artist}
                    ).get("artist_match_score", 0.0)
                    >= 0.5
                    or self.candidate_artist_in_title(
                        expected_artist,
                        str(track.get("provider_title") or track.get("title") or ""),
                    )
                )
            ]
        return [
            track
            for track in tracks
            if isinstance(track, dict)
            and self.candidate_title_matches(track, expected)
            and not self.candidate_has_explicit_artist_mismatch(
                track, expected.get("artist", "")
            )
        ]

    def candidate_significant_title_word_count(self, candidate: dict) -> int:
        """Count meaningful words in the primary song title variant."""
        ignored = {
            "official",
            "audio",
            "video",
            "lyrics",
            "lyric",
            "music",
            "клип",
            "песня",
            "трек",
            "officially",
            "hd",
            "4k",
        }
        stopwords = {
            "на",
            "по",
            "за",
            "от",
            "до",
            "из",
            "не",
            "ни",
            "но",
            "да",
            "ты",
            "он",
            "мы",
            "вы",
            "in",
            "on",
            "at",
            "to",
            "of",
            "by",
            "my",
            "is",
            "it",
            "the",
            "and",
        }
        title = self._dependencies.clean_provider_query_part(
            str(candidate.get("title") or "")
        )
        normalized = title.casefold().replace("ё", "е")
        normalized = re.sub(r"[^\w\s]", " ", normalized, flags=re.UNICODE)
        tokens = [
            token for token in normalized.split() if token and token not in ignored
        ]
        significant_tokens = [token for token in tokens if token not in stopwords]
        return len(significant_tokens or tokens)

    def _title_tokens(self, value: str) -> set[str]:
        """Normalize title tokens while ignoring provider presentation labels."""
        ignored = {
            "official",
            "audio",
            "video",
            "lyrics",
            "lyric",
            "music",
            "клип",
            "песня",
            "трек",
            "officially",
            "hd",
            "4k",
        }
        stopwords = {
            "на",
            "по",
            "за",
            "от",
            "до",
            "из",
            "не",
            "ни",
            "но",
            "да",
            "ты",
            "он",
            "мы",
            "вы",
            "in",
            "on",
            "at",
            "to",
            "of",
            "by",
            "my",
            "is",
            "it",
            "the",
            "and",
        }
        normalized = self._dependencies.normalize_match_text(value)
        all_tokens = {
            token for token in normalized.split() if token and token not in ignored
        }
        significant = all_tokens - stopwords
        return significant or all_tokens

    def _title_overlap_score(self, expected: set[str], actual: set[str]) -> float:
        """Use symmetric precision/recall so extra title words are penalized."""
        if not expected or not actual:
            return 0.0
        shared = expected & actual
        precision = len(shared) / len(actual)
        recall = len(shared) / len(expected)
        return min(precision, recall)

    def _actual_title_without_artist_prefix(
        self, actual_title: str, expected_artist: str
    ) -> str:
        """Remove only an explicit leading 'Artist -' display prefix."""
        normalized_title = self._dependencies.normalize_match_text(actual_title)
        normalized_artist = self._dependencies.normalize_match_text(expected_artist)
        if normalized_artist:
            normalized_title = re.sub(
                rf"^{re.escape(normalized_artist)}\s+",
                "",
                normalized_title,
                count=1,
            )
        return normalized_title

    def candidate_title_overlap(self, track: dict, candidate: dict) -> float:
        """Return symmetric title identity overlap across supported title variants."""
        raw_title = str(candidate.get("title") or "")
        actual_title = str(track.get("title") or "")
        if not title_versions_compatible(raw_title, actual_title):
            return 0.0

        actual_title = self._actual_title_without_artist_prefix(
            actual_title, str(candidate.get("artist") or "")
        )
        actual_variants = title_identity_variants(actual_title)
        scores: list[float] = []
        for actual_variant in actual_variants:
            actual = self._title_tokens(actual_variant)
            actual_translit = self._title_tokens(
                self._dependencies.transliterate_words(actual_variant)
            )
            actual_phonetic = self._title_tokens(
                transliterate_phonetic_ru_en(actual_variant)
            )
            for variant in title_identity_variants(raw_title):
                expected = self._title_tokens(variant)
                if expected:
                    scores.append(self._title_overlap_score(expected, actual))
                expected_translit = self._title_tokens(
                    self._dependencies.transliterate_words(variant)
                )
                if expected_translit:
                    scores.append(
                        self._title_overlap_score(expected_translit, actual_translit)
                    )
                expected_phonetic = self._title_tokens(
                    transliterate_phonetic_ru_en(variant)
                )
                if expected_phonetic:
                    scores.append(
                        self._title_overlap_score(expected_phonetic, actual_phonetic)
                    )
        return max(scores, default=0.0)

    def candidate_artist_in_title(self, artist: str, title: str) -> bool:
        """Check whether the normalized artist name occurs in the full provider title."""

        def normalize(value: str) -> str:
            """Apply the shared text normalizer to one identity field."""
            return self._dependencies.normalize_match_text(value)

        normalized_artist = normalize(artist)
        normalized_title = normalize(title)
        if normalized_artist and re.search(
            rf"(?<!\w){re.escape(normalized_artist)}(?!\w)",
            normalized_title,
        ):
            return True
        phonetic_artist = transliterate_phonetic_ru_en(normalized_artist)
        phonetic_title = transliterate_phonetic_ru_en(normalized_title)
        return bool(
            phonetic_artist
            and re.search(
                rf"(?<!\w){re.escape(phonetic_artist)}(?!\w)",
                phonetic_title,
            )
        )

    def candidate_has_explicit_artist_mismatch(
        self,
        track: dict,
        expected_artist: str,
    ) -> bool:
        """Detect contradictory provider artist metadata without penalizing omissions."""
        generic_values = {"youtube", "soundcloud", "unknown", "unknown artist"}

        def normalize(value: object) -> str:
            """Normalize one provider identity field for mismatch checks."""
            return self._dependencies.normalize_match_text(value)

        expected = normalize(expected_artist)
        artist_verified = track.get("artist_verified")
        evidence_fields = ["artist"] if artist_verified is not False else []
        if artist_verified is True or (
            artist_verified is None and not track.get("is_flat")
        ):
            evidence_fields.append("channel")
        evidence = {normalize(track.get(field)) for field in evidence_fields}
        evidence.discard("")
        evidence.difference_update(generic_values)
        if not expected or not evidence:
            return False

        # Evaluate provider fields independently: a wrong uploader must not
        # overrule an artist field that explicitly identifies the song.
        evidence_scores = [
            self._dependencies.assess_music_candidate(
                {"artist": value},
                {"artist": expected_artist},
            ).get("artist_match_score", 0.0)
            for value in evidence
        ]
        return all(score < 0.5 for score in evidence_scores)

    def candidate_title_matches(self, track: dict, candidate: dict) -> bool:
        """Match title variants only when both missing and extra words are bounded."""
        raw_title = str(candidate.get("title") or "")
        actual_title = str(track.get("title") or "")
        if not title_versions_compatible(raw_title, actual_title):
            return False
        for label in re.findall(r"[\(\[]([^\)\]]*)[\)\]]", raw_title):
            normalized_label = self._dependencies.normalize_match_text(label)
            normalized_base = self._dependencies.normalize_match_text(
                re.sub(r"\s*[\(\[][^\)\]]*[\)\]]", " ", raw_title)
            )
            normalized_actual = self._dependencies.normalize_match_text(actual_title)
            if (
                normalized_label
                and re.search(r"\d", label)
                and normalized_actual == normalized_label
                and normalized_base != normalized_actual
            ):
                return False

        actual_title = self._actual_title_without_artist_prefix(
            actual_title, str(candidate.get("artist") or "")
        )
        actual_variants = title_identity_variants(actual_title)
        for actual_variant in actual_variants:
            actual = self._title_tokens(actual_variant)
            actual_translit = self._title_tokens(
                self._dependencies.transliterate_words(actual_variant)
            )
            if not actual:
                continue
            for variant in title_identity_variants(raw_title):
                expected = self._title_tokens(variant)
                if expected:
                    minimum = 1.0 if len(expected) == 1 else 0.8
                    if self._title_overlap_score(expected, actual) >= minimum:
                        return True
                expected_translit = self._title_tokens(
                    self._dependencies.transliterate_words(variant)
                )
                if expected_translit:
                    minimum = 1.0 if len(expected_translit) == 1 else 0.8
                    if (
                        self._title_overlap_score(expected_translit, actual_translit)
                        >= minimum
                    ):
                        return True
                expected_phonetic = self._title_tokens(
                    transliterate_phonetic_ru_en(variant)
                )
                actual_phonetic = self._title_tokens(
                    transliterate_phonetic_ru_en(actual_variant)
                )
                if expected_phonetic:
                    minimum = 1.0 if len(expected_phonetic) == 1 else 0.8
                    if (
                        self._title_overlap_score(expected_phonetic, actual_phonetic)
                        >= minimum
                    ):
                        return True
        return False
