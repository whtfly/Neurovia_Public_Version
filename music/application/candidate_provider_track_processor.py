"""Normalize and validate individual provider tracks."""

from __future__ import annotations

import logging
import threading

from music.application.candidate_search_dependencies import (
    CandidateProviderSearchDependencies,
)
from music.domain.metadata_sanitizer import clean_artist_name

logger = logging.getLogger("music.provider")


def process_provider_tracks(
    dependencies: CandidateProviderSearchDependencies,
    *,
    cleaned_queries: list[tuple[str, str]],
    grouped: list[list[dict]],
    resolved_metadata_by_url: dict[str, dict | None],
    dropped_by_reason: dict[str, int],
    cancel_event: threading.Event,
    index: int,
    song: dict,
    source: str,
    tracks: list,
) -> None:
    """Validate provider tracks and retain confirmed or safely provisional candidates."""

    def record_drop(reason: str) -> None:
        """Count one provider candidate rejected during identity processing."""
        dropped_by_reason[reason] = dropped_by_reason.get(reason, 0) + 1

    clean_artist, clean_title = cleaned_queries[index]
    matching_song = {
        **song,
        "artist": clean_artist,
        "title": clean_title,
    }
    for track in tracks:
        if cancel_event.is_set():
            return
        if not isinstance(track, dict):
            record_drop("invalid_provider_payload")
            continue
        try:
            identity_track = dependencies.normalise_provider_track_identity(dict(track))
            if cancel_event.is_set():
                return
            # Provider labels are not artist evidence. Keeping a provider name
            # in artist makes an exact distinctive title look like a mismatch.
            if str(identity_track.get("artist") or "").strip().casefold() in {
                "youtube",
                "soundcloud",
                "vk",
            } and not identity_track.get("provider_title"):
                identity_track["artist"] = None
            parsed_provider_title = bool(identity_track.get("provider_title"))
            identity_track["provider_artist"] = track.get("artist")
            parsed_artist = identity_track.get("artist")
            parsed_title = identity_track.get("title")
            query = f"{clean_artist} {clean_title}"
            uploader_artist = next(
                (
                    cleaned
                    for value in (
                        identity_track.get("uploader"),
                        identity_track.get("creator"),
                        identity_track.get("channel"),
                    )
                    if (cleaned := clean_artist_name(value))
                ),
                None,
            )
            if (
                not identity_track.get("artist")
                and uploader_artist
                and dependencies.normalize_match_text(uploader_artist)
                == dependencies.normalize_match_text(clean_artist)
            ):
                identity_track["artist"] = uploader_artist
                identity_track["artist_verified"] = True
                identity_track["uploader_artist_match"] = True

            # Provider collection must stay CPU-only. Reuse an existing metadata
            # cache entry if supplied, but defer new network work to the bounded
            # parallel finalizer after candidate ranking.
            candidate_url = str(identity_track.get("url") or "")
            metadata = (
                resolved_metadata_by_url.get(candidate_url) if candidate_url else None
            )
            if isinstance(metadata, dict):
                identity_track.update(
                    {
                        field: value
                        for field, value in metadata.items()
                        if value is not None
                    }
                )
            if parsed_provider_title:
                if parsed_artist is not None:
                    identity_track["artist"] = parsed_artist
                if parsed_title is not None:
                    identity_track["title"] = parsed_title

            item = dependencies.assess_music_candidate(
                identity_track,
                matching_song,
                query=query,
            )
            # Preserve resolved flat-state to avoid a duplicate metadata fetch.
            # is_flat records whether full metadata extraction succeeded;
            # artist_verified independently records trustworthy artist evidence.
            provider_artist = clean_artist_name(track.get("artist"))
            is_flat = identity_track.get("is_flat")
            if is_flat is None:
                is_flat = not bool(
                    provider_artist or identity_track.get("uploader_artist_match")
                )
            item["is_flat"] = bool(is_flat)
            artist_verified = identity_track.get("artist_verified")
            if artist_verified is None:
                artist_verified = bool(provider_artist) or (
                    bool(identity_track.get("artist")) and not parsed_provider_title
                )
            item["artist_verified"] = bool(artist_verified)
            if identity_track.get("uploader_artist_match"):
                item["uploader_artist_match"] = True
            # yt-dlp's uploader/channel is not the recording artist. Some
            # legacy assessors copy it into the display artist field; clear
            # that unverified value so the bounded metadata finalizer can
            # resolve the flat result before identity acceptance.
            if not artist_verified and not parsed_provider_title:
                item["artist"] = identity_track.get("artist")
            verdict = dependencies.evaluate_candidate_identity(
                identity_track,
                matching_song,
                query=query,
            )
            # Missing artist metadata is uncertainty, not an explicit
            # contradiction, even if a legacy identity adapter says rejected.
            if (
                verdict["status"] == "rejected"
                and verdict.get("reason") == "artist_metadata_missing"
            ):
                verdict = {
                    "status": "uncertain",
                    "reason": "artist_metadata_missing",
                }
            if parsed_provider_title:
                item["provider_title"] = track.get("title")
                item["title"] = identity_track["title"]
                item["artist"] = identity_track["artist"]
            elif not item.get("artist") and identity_track.get("artist"):
                item["artist"] = identity_track["artist"]
            if identity_track.get("channel") and not item.get("channel"):
                item["channel"] = identity_track["channel"]
            # Exact-title recovery must run before the generic rejected branch:
            # normalized equality can still be reported as title_mismatch.
            exact_title = dependencies.normalize_match_text(
                identity_track.get("title") or ""
            ) == dependencies.normalize_match_text(clean_title)
            if verdict["status"] == "rejected" and not (
                exact_title and verdict.get("reason") == "title_mismatch"
            ):
                reason = str(verdict.get("reason") or "rejected")
                record_drop(f"identity_{reason}")
                continue
            if verdict["status"] != "confirmed":
                # Exact distinctive titles can stand in for missing artist metadata,
                # but never for a conflicting artist identity.
                if (
                    exact_title
                    and verdict.get("reason")
                    in {"artist_metadata_missing", "title_mismatch"}
                    and dependencies.candidate_significant_title_word_count(
                        {"title": clean_title}
                    )
                    >= 3
                ):
                    verdict = {
                        "status": "confirmed",
                        "reason": "exact_distinctive_title",
                    }
                elif (
                    verdict["status"] == "uncertain"
                    and verdict.get("reason") == "artist_metadata_missing"
                    and identity_track.get("is_flat")
                ):
                    # Keep flat candidates provisionally: the bounded finalizer
                    # must resolve extractor metadata before artist acceptance.
                    verdict = {
                        "status": "uncertain",
                        "reason": "artist_metadata_missing",
                    }
                else:
                    record_drop("identity_uncertain")
                    continue
            if not dependencies.filter_unwanted_variants(
                [item], f"{clean_artist} {clean_title}".strip()
            ):
                record_drop("unrequested_version")
                continue
            item["title_match"] = True
            item["identity_status"] = verdict["status"]
            item["identity_reason"] = verdict["reason"]
            item["match_confidence"] = 0.9 if verdict["status"] == "confirmed" else 0.55
            item["demotion_reason"] = (
                None if verdict["status"] == "confirmed" else verdict["reason"]
            )
            if cancel_event.is_set():
                return
            item["matched_song"] = f"{song.get('artist') or ''} — {song['title']}"
            grouped[index].append(item)
        except Exception as exc:
            first_processing_error = (
                dropped_by_reason.get("candidate_processing_error", 0) == 0
            )
            record_drop("candidate_processing_error")
            if first_processing_error:
                logger.warning(
                    "[MUSIC][CANDIDATE][PROCESSING_ERROR] source=%s error_type=%s",
                    source,
                    type(exc).__name__,
                    exc_info=True,
                )
            continue
