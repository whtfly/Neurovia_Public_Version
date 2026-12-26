"""Candidate metadata extraction through yt-dlp."""

import logging
import math
import threading
import time
from concurrent.futures import FIRST_COMPLETED, wait
from functools import partial
import inspect
from typing import Any, cast

import yt_dlp

from music.domain.metadata_sanitizer import clean_artist_name
from music.domain.text_normalization import normalize_match_text
from music.infrastructure.provider_runtime import (
    _YtDlpLogger,
    abandon_provider_probe,
    provider_is_available,
    record_provider_failure,
    record_provider_success,
)
from music.infrastructure.providers.yt_dlp_search import _soundcloud_ytdlp_cache_dir

logger = logging.getLogger("music.provider")


class YtDlpMetadataMixin:
    """Resolve ambiguous flat candidates through provider metadata."""

    def _extract_candidate_metadata(
        self,
        candidate: dict,
        cancel_event: threading.Event | None = None,
        *,
        deadline: float | None = None,
    ) -> dict | None:
        """Resolve complete public metadata for one ambiguous flat candidate."""
        if deadline is not None and time.monotonic() >= deadline:
            return None
        source = str(candidate.get("source") or "")
        if source in {"YouTube", "SoundCloud"} and not provider_is_available(
            source, operation="metadata"
        ):
            return None
        semaphore = (
            self.dependencies.youtube_metadata_semaphore
            if source == "YouTube"
            else self.dependencies.soundcloud_search_semaphore
        )
        try:
            provider_slot_acquired = self.dependencies.acquire_provider_slot(
                semaphore,
                cancel_event,
                min(0.2, max(0.0, deadline - time.monotonic()))
                if deadline is not None
                else 0.2,
            )
        except Exception:
            if source in {"YouTube", "SoundCloud"}:
                abandon_provider_probe(source, operation="metadata")
            raise
        if not provider_slot_acquired:
            if source in {"YouTube", "SoundCloud"}:
                abandon_provider_probe(source, operation="metadata")
            return None

        try:
            if (
                (cancel_event is not None and cancel_event.is_set())
                or (deadline is not None and time.monotonic() >= deadline)
            ):
                return None
            options: dict[str, Any] = {
                "quiet": True,
                "no_warnings": True,
                "noplaylist": True,
                "skip_download": True,
                "cachedir": (
                    _soundcloud_ytdlp_cache_dir() if source == "SoundCloud" else False
                ),
                "socket_timeout": (
                    min(2.0, max(0.001, deadline - time.monotonic()))
                    if deadline is not None
                    else 2
                ),
                "retries": 0,
                "extractor_retries": 0,
                "logger": _YtDlpLogger(),
            }
            if source == "YouTube":
                options["_neurovia_youtube_egress"] = True
            self.dependencies.build_ydl_options(options)
            with yt_dlp.YoutubeDL(cast(Any, options)) as ydl:
                info = ydl.extract_info(
                    str(candidate.get("url") or ""),
                    download=False,
                )
            # extract_info is synchronous and may finish after cancellation;
            # discard its result before updating provider health or metadata.
            if (
                (cancel_event is not None and cancel_event.is_set())
                or (deadline is not None and time.monotonic() >= deadline)
            ):
                return None
            if not isinstance(info, dict):
                return None
            is_playlist = bool(
                info.get("entries")
                or str(info.get("_type") or "").casefold() in {"playlist", "multi_video"}
            )

            artist_value = info.get("artist")
            artist = str(artist_value).strip() if artist_value else None
            uploader = str(
                info.get("uploader") or info.get("creator") or ""
            ).strip() or None
            channel = str(info.get("channel") or uploader or "").strip() or None
            if source == "SoundCloud" and not artist:
                # SoundCloud titles frequently contain only the track name;
                # use a real uploader identity when yt-dlp has no artist field.
                uploader_artist = next(
                    (
                        cleaned
                        for value in (
                            info.get("uploader"),
                            info.get("creator"),
                            info.get("channel"),
                        )
                        if (cleaned := clean_artist_name(value))
                    ),
                    None,
                )
                track_title = str(
                    info.get("title")
                    or candidate.get("provider_title")
                    or candidate.get("title")
                    or ""
                ).strip()
                if (
                    uploader_artist
                    and normalize_match_text(uploader_artist)
                    != normalize_match_text(track_title)
                ):
                    artist = uploader_artist
            duration_value = info.get("duration")
            try:
                duration = (
                    float(duration_value)
                    if not isinstance(duration_value, bool)
                    and duration_value not in (None, "")
                    else None
                )
                if duration is not None and (
                    not math.isfinite(duration) or duration <= 0
                ):
                    duration = None
            except (TypeError, ValueError, OverflowError):
                duration = None
            if source in {"YouTube", "SoundCloud"}:
                record_provider_success(source, operation="metadata")
            return {
                "artist": artist,
                "uploader": uploader,
                "channel": channel,
                "duration": duration,
                "title": str(info.get("title") or "").strip() or None,
                "webpage_url": str(info.get("webpage_url") or "").strip() or None,
                "is_playlist": is_playlist,
                # Extraction completed even when yt-dlp has no explicit artist.
                # Artist identity is represented independently from flat metadata.
                "is_flat": False,
                "artist_verified": bool(artist),
            }
        except Exception as exc:
            message = str(exc)
            normalized_message = message.casefold()
            if source == "YouTube" and _YtDlpLogger._is_age_restriction(message):
                record_provider_success(source, operation="metadata")
            elif source in {"YouTube", "SoundCloud"} and (
                _YtDlpLogger._is_transient_network_error(message)
                or _YtDlpLogger._is_server_error(message)
                or "429" in normalized_message
                or "too many requests" in normalized_message
            ):
                record_provider_failure(
                    source,
                    operation="metadata",
                    cooldown_seconds=90.0 if "429" in normalized_message else 45.0,
                )
            logger.debug(
                "[MUSIC][METADATA][UNAVAILABLE] source=%s type=%s",
                source,
                type(exc).__name__,
            )
            return None
        finally:
            if source in {"YouTube", "SoundCloud"}:
                abandon_provider_probe(source, operation="metadata")
            release_slot = getattr(semaphore, "release", None)
            if callable(release_slot):
                release_slot()

    def _resolve_flat_candidate_metadata(
        self,
        candidates: list[dict],
        cancel_event: threading.Event | None = None,
        *,
        extract_candidate_metadata=None,
        deadline: float | None = None,
    ) -> list[dict]:
        """Resolve at most three ambiguous flat results within a short deadline."""
        if cancel_event is not None and cancel_event.is_set():
            return candidates

        def has_high_identity_confidence(item: dict) -> bool:
            confidence = item.get("match_confidence")
            if isinstance(confidence, bool):
                return False
            if isinstance(confidence, str):
                normalized = confidence.strip().casefold()
                if normalized == "high":
                    return True
                try:
                    confidence = float(normalized)
                except (TypeError, ValueError, OverflowError):
                    return False
            try:
                score = float(confidence)
            except (TypeError, ValueError, OverflowError):
                return False
            return math.isfinite(score) and score >= 0.8

        eligible = [
            item
            for item in candidates
            if isinstance(item, dict)
            and item.get("is_flat")
            and item.get("identity_reason") != "exact_distinctive_title"
            and (
                not str(item.get("artist") or "").strip()
                or not has_high_identity_confidence(item)
            )
        ][:3]
        if not eligible:
            return candidates

        metadata_executor = getattr(
            self, "_metadata_executor", self.dependencies.search_executor
        )
        metadata_deadline = time.monotonic() + 2.5
        if deadline is not None:
            metadata_deadline = min(metadata_deadline, deadline)
        if metadata_deadline <= time.monotonic():
            return candidates
        futures = {}
        future_cancel_events = {}
        completion_events = {}
        completion_times = {}
        for candidate in eligible:
            if (
                (cancel_event is not None and cancel_event.is_set())
                or time.monotonic() >= metadata_deadline
            ):
                break
            try:
                provider_cancel_event = threading.Event()
                extractor = (
                    extract_candidate_metadata
                    if callable(extract_candidate_metadata)
                    else self.dependencies.extract_candidate_metadata
                )
                signature_target = getattr(extractor, "side_effect", None)
                if not callable(signature_target):
                    signature_target = extractor
                try:
                    extractor_parameters = inspect.signature(
                        signature_target
                    ).parameters
                except (TypeError, ValueError):
                    extractor_parameters = {}
                accepts_deadline = "deadline" in extractor_parameters or any(
                    parameter.kind is inspect.Parameter.VAR_KEYWORD
                    for parameter in extractor_parameters.values()
                )
                if accepts_deadline:
                    extractor = partial(extractor, deadline=metadata_deadline)
                future = self.dependencies.submit_with_context(
                    metadata_executor,
                    extractor,
                    candidate,
                    provider_cancel_event,
                )
            except Exception:
                logger.debug(
                    "[MUSIC][METADATA][SUBMIT_FAILED]",
                    exc_info=True,
                )
                continue
            if future is None or not callable(
                getattr(future, "add_done_callback", None)
            ):
                logger.debug("[MUSIC][METADATA][SUBMIT_REJECTED]")
                continue
            future_cancel_events[future] = provider_cancel_event
            completion_event = threading.Event()
            completion_events[future] = completion_event
            futures[future] = candidate

            def mark_completed(completed_future, event=completion_event):
                completion_times[completed_future] = time.monotonic()
                event.set()

            try:
                future.add_done_callback(mark_completed)
            except Exception:
                futures.pop(future, None)
                completion_events.pop(future, None)
                future_cancel_events.pop(future, None)
                provider_cancel_event.set()
                logger.debug(
                    "[MUSIC][METADATA][CALLBACK_REGISTRATION_FAILED]",
                    exc_info=True,
                )
                future.cancel()

        if not futures:
            return candidates

        pending = set(futures)
        while pending and not (cancel_event is not None and cancel_event.is_set()):
            remaining = metadata_deadline - time.monotonic()
            if remaining <= 0:
                break
            _done_now, pending = wait(
                pending,
                timeout=min(0.2, remaining),
                return_when=FIRST_COMPLETED,
            )

        if cancel_event is not None and cancel_event.is_set():
            for future in pending:
                future_cancel_events[future].set()
                future.cancel()
            return candidates

        completed = set()
        for future in futures:
            event = completion_events[future]
            event.wait(timeout=0.01)
            completed_at = completion_times.get(future)
            if completed_at is not None and completed_at <= metadata_deadline:
                completed.add(future)
            else:
                future_cancel_events[future].set()
                future.cancel()

        resolved_by_url = {}
        for future in futures:
            if cancel_event is not None and cancel_event.is_set():
                return candidates
            if future not in completed:
                continue
            try:
                metadata = future.result()
            except Exception:
                logger.debug(
                    "[MUSIC][METADATA][ERROR]",
                    exc_info=True,
                )
                continue
            if not isinstance(metadata, dict) or not metadata:
                continue
            url = str(futures[future].get("url") or "")
            if url:
                resolved_by_url[url] = metadata

        resolved = []
        for candidate in candidates:
            item = dict(candidate)
            metadata = resolved_by_url.get(str(item.get("url") or ""))
            if metadata:
                item.update(
                    {
                        field: value
                        for field, value in metadata.items()
                        if value is not None
                    }
                )
                # The candidate may already carry artist_verified=False from
                # its flat search payload. The extractor's artist field is new
                # evidence and must upgrade that provisional trust state unless
                # the extractor explicitly supplied its own verification flag.
                if (
                    "artist_verified" not in metadata
                    and str(metadata.get("artist") or "").strip()
                ):
                    item["artist_verified"] = True
            resolved.append(item)
        return resolved
