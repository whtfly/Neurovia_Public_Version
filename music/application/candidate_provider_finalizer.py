"""Final metadata enrichment and identity revalidation for provider candidates."""

from __future__ import annotations

import threading

from music.application.candidate_search_dependencies import (
    CandidateProviderSearchDependencies,
)
from music.domain.identity_matching import title_versions_compatible
from music.domain.metadata_sanitizer import (
    apply_sanitized_metadata,
    clean_artist_name,
    parse_duration_seconds,
)


def finalize_candidate_metadata(
    dependencies: CandidateProviderSearchDependencies,
    *,
    combined: list[dict],
    grouped: list[list[dict]],
    cleaned_queries: list[tuple[str, str]],
    resolved_metadata_by_url: dict[str, dict | None],
    cancel_event: threading.Event,
    max_results: int,
    result_collector,
    dropped_by_reason: dict[str, int],
    deadline: float | None = None,
) -> list[dict] | None:
    """Resolve flat metadata, revalidate identity, and finalize selected results."""
    unresolved = [
        item
        for item in combined
        if str(item.get("url") or "") not in resolved_metadata_by_url
    ]
    resolved = (
        dependencies.resolve_flat_candidate_metadata(
            unresolved,
            cancel_event=cancel_event,
            deadline=deadline,
        )
        if unresolved
        else []
    )
    if cancel_event.is_set():
        return None

    resolved_by_url = {
        **resolved_metadata_by_url,
        **{
            str(item.get("url") or ""): item
            for item in resolved
            if item.get("url")
        },
    }
    # Keep successful metadata resolution across any subsequent finalization
    # pass so a candidate URL is never enriched by a second network request.
    resolved_metadata_by_url.update(resolved_by_url)
    for index, group in enumerate(grouped):
        if cancel_event.is_set():
            return None
        clean_artist, clean_title = cleaned_queries[index]
        matching_song = {
            "artist": clean_artist,
            "title": clean_title,
        }
        validated_group = []
        for track in group:
            if cancel_event.is_set():
                return None
            item = dict(track)
            # Preserve parsed identity if flat metadata supplies only an uploader.
            parsed_identity = bool(item.get("provider_title"))
            parsed_artist = item.get("artist")
            parsed_title = item.get("title")
            metadata = resolved_by_url.get(str(item.get("url") or ""))
            if metadata:
                item.update(metadata)
                # Metadata adapters may return an explicit artist without the
                # newer trust flag. Treat that field as verified only when the
                # extractor supplied it; uploader/channel alone never qualifies.
                if "artist_verified" not in metadata:
                    item["artist_verified"] = bool(
                        str(metadata.get("artist") or "").strip()
                    )
            if parsed_identity:
                item["title"] = parsed_title
                if not (
                    item.get("artist_verified") is True
                    and clean_artist_name(parsed_artist) is None
                ):
                    item["artist"] = parsed_artist
                    # Parsed display-title identity is not extractor-verified metadata.
                    item["artist_verified"] = False
                else:
                    item["raw_artist"] = item.get("artist")
            item = apply_sanitized_metadata(item)

            verdict = dependencies.evaluate_candidate_identity(
                item,
                matching_song,
                query=f"{clean_artist} {clean_title}",
            )
            if cancel_event.is_set():
                return None
            exact_title = dependencies.normalize_match_text(
                item.get("title") or ""
            ) == dependencies.normalize_match_text(clean_title)
            # Preserve exact distinctive-title confirmation only while metadata
            # remains inconclusive; a discovered conflicting artist still rejects.
            if (
                verdict["status"] != "confirmed"
                and track.get("identity_reason") == "exact_distinctive_title"
                and exact_title
                and verdict.get("reason")
                in {
                    "artist_metadata_missing",
                    "title_mismatch",
                }
                and dependencies.candidate_significant_title_word_count(
                    {"title": clean_title}
                )
                >= 3
            ):
                verdict = {
                    "status": "confirmed",
                    "reason": "exact_distinctive_title",
                }
            if verdict["status"] != "confirmed":
                continue

            item.update(
                dependencies.assess_music_candidate(
                    item,
                    matching_song,
                    query=f"{clean_artist} {clean_title}",
                )
            )
            item["identity_status"] = verdict["status"]
            item["identity_reason"] = verdict["reason"]
            if dependencies.filter_unwanted_variants(
                [item], f"{clean_artist} {clean_title}".strip()
            ):
                validated_group.append(item)
            else:
                dropped_by_reason["unrequested_version"] = (
                    dropped_by_reason.get("unrequested_version", 0) + 1
                )
        grouped[index] = validated_group

    combined = result_collector.combine(max_results)
    if cancel_event.is_set():
        return None

    # Metadata resolution can make cross-provider flat results converge on
    # the same recording. Keep the strongest candidate once identity is known,
    # while preserving genuinely different versions and durations.
    deduplicated = []
    seen_recordings: dict[tuple[str, str, str], list[tuple[str, float | None]]] = {}
    for item in combined:
        artist_key = dependencies.normalize_match_text(item.get("artist") or "")
        title = str(item.get("title") or "")
        title_key = dependencies.normalize_match_text(title)
        if not artist_key or not title_key:
            deduplicated.append(item)
            continue
        duration = parse_duration_seconds(item.get("duration"))
        # Metadata-resolved flat uploads that converge on one recording are
        # duplicates; verified provider copies remain selectable alternatives.
        source_key = str(item.get("source") or "").strip().casefold()
        identity = (artist_key, title_key, source_key)
        previous = seen_recordings.setdefault(identity, [])
        duplicate = any(
            title_versions_compatible(title, existing_title)
            and (
                duration is None
                or existing_duration is None
                or abs(duration - existing_duration) <= 12
            )
            for existing_title, existing_duration in previous
        )
        if duplicate:
            continue
        previous.append((title, duration))
        deduplicated.append(item)
    combined = deduplicated[:max_results]
    if len(combined) < max_results:
        refill_candidates = [
            apply_sanitized_metadata(dict(item))
            for group in grouped
            for item in group
            if isinstance(item, dict)
        ]
        for item in refill_candidates:
            if len(combined) >= max_results:
                break
            artist_key = dependencies.normalize_match_text(
                item.get("canonical_artist") or item.get("artist") or ""
            )
            title = str(item.get("canonical_title") or item.get("title") or "")
            title_key = dependencies.normalize_match_text(title)
            source_key = str(item.get("source") or "").strip().casefold()
            if not artist_key or not title_key:
                continue
            duration = parse_duration_seconds(item.get("duration"))
            identity = (artist_key, title_key, source_key)
            previous = seen_recordings.setdefault(identity, [])
            duplicate = any(
                title_versions_compatible(title, existing_title)
                and (
                    duration is None
                    or existing_duration is None
                    or abs(duration - existing_duration) <= 12
                )
                for existing_title, existing_duration in previous
            )
            if duplicate:
                continue
            previous.append((title, duration))
            combined.append(item)

    for item in combined:
        matched_artist, _separator, matched_title = str(
            item.get("matched_song") or ""
        ).partition(" — ")
        clean_artist = dependencies.clean_provider_query_part(matched_artist)
        clean_title = dependencies.clean_provider_query_part(matched_title)
        item.update(
            dependencies.assess_music_candidate(
                item,
                {"artist": clean_artist, "title": clean_title},
                query=f"{clean_artist} {clean_title}".strip(),
            )
        )

    if cancel_event.is_set():
        return None
    return combined
