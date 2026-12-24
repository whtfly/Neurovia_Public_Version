"""Primary provider-result normalization and relevance filtering."""

from __future__ import annotations

import math
import re
from typing import Any


def _deduplicate_primary_recordings(
    candidates: list[dict],
    dependencies: Any,
) -> list[dict]:
    """Remove same-provider copies of one recording within a 12-second window."""
    selected: list[dict] = []
    seen: dict[tuple[str, str, str], list[float | None]] = {}
    for candidate in candidates:
        artist = dependencies.normalize_match_text(candidate.get("artist") or "")
        title = re.sub(
            r"\([^)]*\)|\[[^]]*\]|\{[^}]*\}",
            " ",
            str(candidate.get("title") or ""),
        )
        title_key = dependencies.normalize_match_text(title)
        source = (str(candidate.get("source") or "").strip() or "unknown").casefold()
        try:
            value = float(candidate.get("duration") or 0)
            duration = value if math.isfinite(value) and value > 0 else None
        except (TypeError, ValueError, OverflowError):
            duration = None
        identity = (artist, title_key, source)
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
    """Prefer up to two SoundCloud and three YouTube results, then fill gaps."""
    soundcloud = [
        item
        for item in candidates
        if "soundcloud" in str(item.get("source") or "").casefold()
        or "soundcloud.com" in str(item.get("url") or "").casefold()
    ]
    youtube = [
        item
        for item in candidates
        if "youtube" in str(item.get("source") or "").casefold()
        or "youtube.com" in str(item.get("url") or "").casefold()
        or "youtu.be/" in str(item.get("url") or "").casefold()
    ]
    classified_ids = {id(item) for item in soundcloud + youtube}
    other = [item for item in candidates if id(item) not in classified_ids]
    selected = soundcloud[:2] + youtube[:3]
    if len(selected) < max_results:
        selected_ids = {id(item) for item in selected}
        selected.extend(
            item
            for item in soundcloud[2:] + youtube[3:] + other
            if id(item) not in selected_ids
        )
    return selected[:max_results]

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
            url = item.get("url")
            if not isinstance(url, str):
                continue
            url = url.strip()
            if not url or url in seen_urls:
                continue
            seen_urls.add(url)
            results.append(item)

    raw_results = [
        dependencies.normalise_provider_track_identity(item) for item in results
    ]
    preliminary = dependencies.rank_music_results(
        raw_results,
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
        preliminary = [
            item
            for item in preliminary
            if item.get("artist_match_score", 0.0) >= 0.5
            or dependencies.candidate_artist_in_title(
                str(expected["artist"]),
                str(item.get("title") or ""),
            )
        ]
    elif not expected and not allow_unverified:
        preliminary = [item for item in preliminary if item.get("title_match", True)]
    elif allow_unverified and not preliminary:
        preliminary = raw_results

    preliminary = _deduplicate_primary_recordings(preliminary, dependencies)
    selected = _balance_primary_provider_results(preliminary, max_results)
    return results, raw_results, preliminary, selected or None
