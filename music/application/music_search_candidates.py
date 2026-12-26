"""Primary provider-result normalization and relevance filtering."""

from __future__ import annotations

import math
from typing import Any

from music.domain.metadata_sanitizer import (
    apply_sanitized_metadata,
    parse_duration_seconds,
    sanitize_track_metadata,
)


def _candidate_confidence_tier(candidate: dict) -> int:
    """Rank candidates into display tiers: 2=confirmed (✓), 1=probable (~), 0=possible (?)."""
    if not isinstance(candidate, dict):
        return 0
    identity_status = str(candidate.get("identity_status") or "").casefold()
    confidence = candidate.get("match_confidence")
    if candidate.get("_catalog_confirmed") is True or identity_status == "confirmed":
        return 2
    if identity_status not in {"uncertain", "alternative"}:
        if isinstance(confidence, (int, float)) and not isinstance(confidence, bool):
            if confidence >= 0.80:
                return 2
            if confidence >= 0.55:
                return 1
        elif str(confidence or "").casefold() == "high":
            return 2
    if str(confidence or "").casefold() == "medium":
        return 1
    if isinstance(confidence, (int, float)) and not isinstance(confidence, bool):
        if confidence >= 0.55:
            return 1
    if identity_status == "uncertain" and candidate.get("title_match") is True:
        return 1
    return 0


def _deduplicate_primary_recordings(
    candidates: list[dict],
    dependencies: Any,
) -> list[dict]:
    """Remove same-provider copies of one recording within a 12-second window."""
    selected: list[dict] = []
    seen: dict[tuple[str, str, str, str], list[float | None]] = {}
    for candidate in candidates:
        metadata = sanitize_track_metadata(
            candidate.get("provider_title") or candidate.get("title") or "",
            candidate.get("canonical_artist") or candidate.get("artist"),
        )
        artist = dependencies.normalize_match_text(
            candidate.get("canonical_artist")
            or candidate.get("artist")
            or metadata.canonical_artist
            or ""
        ).replace(" ", "")
        title_key = dependencies.normalize_match_text(
            candidate.get("canonical_title") or metadata.canonical_title
        ).replace(" ", "")
        source = (str(candidate.get("source") or "").strip() or "unknown").casefold()
        version_type = str(
            candidate.get("version_type")
            or metadata.version_type
            or "original_or_unspecified"
        ).casefold()
        try:
            value = float(candidate.get("duration") or 0)
            duration = value if math.isfinite(value) and value > 0 else None
        except (TypeError, ValueError, OverflowError):
            duration = None
        identity = (artist, title_key, source, version_type)
        previous = seen.get(identity, [])
        if artist and title_key and any(
            item is None or duration is None or abs(item - duration) <= 12
            for item in previous
        ):
            continue
        selected.append(candidate)
        if artist and title_key:
            seen.setdefault(identity, []).append(duration)
    return selected


def _balance_primary_provider_results(
    candidates: list[dict],
    max_results: int,
) -> list[dict]:
    """Order by confidence tier (✓ -> ~ -> ?) while balancing up to 2 SC and 3 YT."""
    if not candidates or max_results < 1:
        return []

    prioritized = [
        item
        for _, item in sorted(
            enumerate(candidates),
            key=lambda pair: (-_candidate_confidence_tier(pair[1]), pair[0]),
        )
    ]
    soundcloud = [
        item
        for item in prioritized
        if "soundcloud" in str(item.get("source") or "").casefold()
        or "soundcloud.com" in str(item.get("url") or "").casefold()
    ]
    youtube = [
        item
        for item in prioritized
        if "youtube" in str(item.get("source") or "").casefold()
        or "youtube.com" in str(item.get("url") or "").casefold()
        or "youtu.be/" in str(item.get("url") or "").casefold()
    ]
    classified_ids = {id(item) for item in soundcloud + youtube}
    other = [item for item in prioritized if id(item) not in classified_ids]

    selected = soundcloud[:2] + youtube[:3]
    if len(selected) < max_results:
        selected_ids = {id(item) for item in selected}
        selected.extend(
            item
            for item in soundcloud[2:] + youtube[3:] + other
            if id(item) not in selected_ids
        )
    selected = selected[:max_results]
    return [
        item
        for _, item in sorted(
            enumerate(selected),
            key=lambda pair: (-_candidate_confidence_tier(pair[1]), pair[0]),
        )
    ]


def prepare_primary_results(
    youtube_results: list[dict],
    soundcloud_results: list[dict],
    query: str,
    expected: dict | None,
    max_results: int,
    dependencies: Any,
    *,
    allow_unverified: bool = False,
) -> tuple[list[dict], list[dict], list[dict], list[dict] | None]:
    """Interleave provider pages, normalize identities, and apply intent filters.

    The returned raw pool remains available for retry merging and cache writes;
    preliminary results preserve the existing fast-path selection semantics.
    """
    results: list[dict] = []
    seen_urls: set[str] = set()
    for index in range(max(len(youtube_results), len(soundcloud_results))):
        for collection in (youtube_results, soundcloud_results):
            if index >= len(collection):
                continue
            item = collection[index]
            if not isinstance(item, dict):
                continue
            duration = parse_duration_seconds(item.get("duration"))
            if duration is not None and duration > 900:
                continue
            url = item.get("url")
            if not isinstance(url, str):
                continue
            url = url.strip()
            if not url or url in seen_urls:
                continue
            seen_urls.add(url)
            results.append(item)

    # Keep provider metadata intact for retries and variant filtering.
    # Canonical/display metadata belongs on the ranking copy, not the raw pool.
    raw_results = [
        dependencies.normalise_provider_track_identity(item)
        for item in results
    ]
    ranked_results = [
        apply_sanitized_metadata(item)
        for item in raw_results
    ]
    preliminary = dependencies.rank_music_results(
        ranked_results,
        query,
        expected=expected,
    )
    if expected and expected.get("title"):
        preliminary = [
            item
            for item in preliminary
            if dependencies.candidate_title_matches(item, expected)
            and not dependencies.candidate_has_explicit_artist_mismatch(
                item,
                str(expected.get("artist") or ""),
            )
        ]
    elif expected and expected.get("artist"):
        expected_artist = str(expected["artist"])
        preliminary = [
            item
            for item in preliminary
            if not dependencies.candidate_has_explicit_artist_mismatch(
                item,
                expected_artist,
            )
            and (
                item.get("artist_match_score", 0.0) >= 0.5
                or dependencies.candidate_artist_in_title(
                    expected_artist,
                    str(item.get("title") or ""),
                )
            )
        ]
    elif not expected and not allow_unverified:
        preliminary = [item for item in preliminary if item.get("title_match", True)]
    elif allow_unverified and not preliminary:
        preliminary = raw_results

    preliminary = _deduplicate_primary_recordings(preliminary, dependencies)
    selected = _balance_primary_provider_results(preliminary, max_results)
    return results, raw_results, preliminary, selected or None
