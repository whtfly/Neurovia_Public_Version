"""Fair aggregation and deduplication of provider candidate groups."""

from __future__ import annotations

import math
import re

from music.application.candidate_search_dependencies import (
    CandidateProviderSearchDependencies,
)
from music.domain.identity_matching import title_versions_compatible


def combine_provider_candidate_groups(
    dependencies: CandidateProviderSearchDependencies,
    grouped: list[list[dict]],
    max_results: int,
) -> list[dict]:
    """Merge candidate groups fairly and deduplicate URLs and track identities."""
    if (
        not isinstance(max_results, int)
        or isinstance(max_results, bool)
        or max_results < 1
    ):
        raise ValueError("max_results must be positive integer")

    combined: list[dict] = []
    seen_urls: set[str] = set()
    seen_identities: dict[tuple[str, str, str], list[tuple[float | None, str]]] = {}
    provider_counts: dict[str, int] = {}
    provider_limit = max_results
    for group in grouped:
        group[:] = [item for item in group if isinstance(item, dict)]

        def ranking_score(item: dict) -> float:
            """Treat malformed/non-finite scores as neutral rather than aborting."""
            try:
                score = float(item.get("ranking_score") or 0)
            except (TypeError, ValueError, OverflowError):
                return 0.0
            return score if math.isfinite(score) else 0.0

        group.sort(key=ranking_score, reverse=True)
    max_group_size = max((len(group) for group in grouped), default=0)
    for rank in range(max_group_size):
        for group in grouped:
            if rank >= len(group):
                continue
            track = group[rank]
            raw_url = track.get("url")
            if not isinstance(raw_url, str):
                continue
            url = raw_url.strip()
            source_name = (
                str(track.get("source") or "").strip() or "unknown"
            ).casefold()
            artist_key = dependencies.normalize_match_text(track.get("artist") or "")
            raw_title = str(track.get("title") or "")
            base_title = re.sub(r"\([^)]*\)|\[[^]]*\]|\{[^}]*\}", " ", raw_title)
            title_key = dependencies.normalize_match_text(base_title)
            try:
                duration_value = float(track.get("duration") or 0)
                duration = (
                    duration_value
                    if math.isfinite(duration_value) and duration_value > 0
                    else None
                )
            except (TypeError, ValueError, OverflowError):
                duration = None
            # Deduplicate within a provider; cross-provider alternatives remain selectable.
            identity_key = (artist_key, title_key, source_name)
            previous_tracks = seen_identities.get(identity_key, [])
            duplicate_identity = bool(
                artist_key
                and title_key
                and any(
                    title_versions_compatible(raw_title, previous_title)
                    and (
                        previous_duration is None
                        or duration is None
                        or abs(previous_duration - duration) <= 12
                    )
                    for previous_duration, previous_title in previous_tracks
                )
            )
            if (
                not url
                or url in seen_urls
                or provider_counts.get(source_name, 0) >= provider_limit
                or duplicate_identity
            ):
                continue
            seen_urls.add(url)
            if artist_key and title_key:
                seen_identities.setdefault(identity_key, []).append((duration, raw_title))
            provider_counts[source_name] = provider_counts.get(source_name, 0) + 1
            combined.append(track)

    soundcloud = [
        item
        for item in combined
        if "soundcloud" in str(item.get("source") or "").casefold()
        or "soundcloud.com" in str(item.get("url") or "").casefold()
    ]
    youtube = [
        item
        for item in combined
        if "youtube" in str(item.get("source") or "").casefold()
        or "youtube.com" in str(item.get("url") or "").casefold()
        or "youtu.be/" in str(item.get("url") or "").casefold()
    ]
    classified_ids = {id(item) for item in soundcloud + youtube}
    other = [item for item in combined if id(item) not in classified_ids]

    selected = soundcloud[:2] + youtube[:3]
    if len(selected) < max_results:
        selected_ids = {id(item) for item in selected}
        fallback = (
            soundcloud[2:] + youtube[3:] + other
            if soundcloud and youtube
            else soundcloud[2:] + youtube[3:] + other
        )
        selected.extend(
            item for item in fallback if id(item) not in selected_ids
        )
    return selected[:max_results]
