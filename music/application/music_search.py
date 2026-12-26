"""Primary audio search orchestration.

Provider and ranking capabilities are supplied through explicit dependencies.
"""

from __future__ import annotations

import inspect
import logging
import math
import re
import threading
import time
from concurrent.futures import Future, wait
from dataclasses import dataclass
from typing import Any

from music.application.lyric_consensus import (
    ConsensusTrackIdentity,
    canonicalize_track_url,
    classify_music_version,
    extract_consensus_track_identity,
    is_literal_lyric_query_title,
    is_literal_lyric_singleton,
)
from music.application.music_search_candidates import (
    _balance_primary_provider_results,
    _deduplicate_primary_recordings,
    prepare_primary_results,
)
from music.application.music_search_execution import ProviderExecution
from music.application.music_search_policy import (
    filter_catalog_degraded_single_word_candidates,
    provider_search_deadline,
)
from music.application.music_search_reporting import (
    log_search_summary,
    read_primary_provider,
)
from music.domain.direct_music_url import is_allowed_direct_music_url
from music.domain.metadata_sanitizer import (
    apply_sanitized_metadata,
    clean_artist_name,
    normalize_soundcloud_search_query,
    sanitize_track_metadata,
)
from music.domain.models.search_deadline import SearchDeadline
from music.domain.results.provider_outcome import (
    ProviderOutcome,
    ProviderStatus as DomainProviderStatus,
)
from music.domain.results.search_result import SearchResult

logger = logging.getLogger("music.provider")


def _submit_primary_provider(
    dependencies,
    provider,
    search_method,
    query,
    max_results,
    cancel_event,
    deadline=None,
):
    """Submit one primary provider without aborting the other provider on rejection."""
    try:
        provider_kwargs = {"cancel_event": cancel_event}
        try:
            parameters = inspect.signature(search_method).parameters
        except (TypeError, ValueError):
            parameters = {}
        if deadline is not None and (
            "deadline" in parameters
            or any(
                parameter.kind is inspect.Parameter.VAR_KEYWORD
                for parameter in parameters.values()
            )
        ):
            provider_kwargs["deadline"] = deadline
        future = dependencies.submit_with_context(
            dependencies.search_executor,
            dependencies.invoke_provider_outcome,
            provider,
            search_method,
            query,
            max_results,
            **provider_kwargs,
        )
        if future is not None:
            return future
        error_type = "ExecutorRejected"
    except Exception as exc:
        error_type = type(exc).__name__
        logger.warning(
            "[MUSIC][SEARCH][PROVIDER_SUBMIT_FAILED] provider=%s error_type=%s",
            provider,
            error_type,
        )

    if error_type == "ExecutorRejected":
        logger.warning(
            "[MUSIC][SEARCH][PROVIDER_SUBMIT_REJECTED] provider=%s",
            provider,
        )
    failed = Future()
    failed.set_result(
        dependencies.provider_outcome(
            provider=provider,
            status=dependencies.provider_status.ERROR,
            error_type=error_type,
            retryable=True,
        )
    )
    return failed


_MAX_TRACK_DURATION_SECONDS = 900
_MIX_QUERY_PATTERN = re.compile(
    r"(?<!\w)(?:mix(?:es)?|set|"
    r"микс(?:ы|а|ов)?|сет(?:ы|а|ов)?|сборник(?:и|а|ов)?)(?!\w)",
    re.IGNORECASE,
)


def _allows_long_duration(query: str) -> bool:
    """Retained for internal compatibility; live filtering enforces <= 900s strictly."""
    return bool(_MIX_QUERY_PATTERN.search(str(query or "")))


def _track_duration_seconds(track: dict) -> float | None:
    """Parse a known provider duration; unknown values remain eligible."""
    value = track.get("duration")
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, (int, float)):
        if not math.isfinite(value) or value < 0:
            return None
        return float(value)
    if not isinstance(value, str) or not value.strip():
        return None
    value = value.strip()
    if ":" in value:
        parts = value.split(":")
        if len(parts) not in (2, 3) or not all(part.isdigit() for part in parts):
            return None
        numbers = [int(part) for part in parts]
        if len(numbers) == 2:
            minutes, seconds = numbers
            return minutes * 60 + seconds if seconds < 60 else None
        hours, minutes, seconds = numbers
        return hours * 3600 + minutes * 60 + seconds if minutes < 60 and seconds < 60 else None
    try:
        numeric = float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    return numeric if math.isfinite(numeric) and numeric >= 0 else None


def _filter_long_duration_results(results: list[dict], query: str) -> list[dict]:
    """Enforce the strict 15-minute (900s) cap across all audio candidates."""
    return [
        item for item in results
        if not isinstance(item, dict)
        or (duration := _track_duration_seconds(item)) is None
        or duration <= _MAX_TRACK_DURATION_SECONDS
    ]


def _backfill_relevant_candidates(
    ranked_candidates: list[dict],
    raw_candidates: list[dict],
    query: str,
    dependencies: Any,
    max_results: int,
    *,
    expected_artist: str | None = None,
) -> list[dict]:
    """Backfill strict ranking gaps with non-zero-relevance provider candidates."""
    if len(ranked_candidates) >= max_results or not raw_candidates:
        return ranked_candidates
    try:
        supplemental = dependencies.rank_music_results(raw_candidates, query)
    except Exception:
        logger.warning("[MUSIC][SEARCH][RELEVANT_BACKFILL_FAILED]", exc_info=True)
        return ranked_candidates
    if not isinstance(supplemental, (list, tuple)):
        return ranked_candidates

    merged = [dict(item) for item in ranked_candidates if isinstance(item, dict)]
    seen_urls = {
        canonicalize_track_url(item.get("url"))
        for item in merged
        if item.get("url")
    }
    for raw_item in supplemental:
        if not isinstance(raw_item, dict):
            continue
        candidate = dict(raw_item)
        if str(candidate.get("identity_status") or "").casefold() == "rejected":
            continue
        if expected_artist and dependencies.candidate_has_explicit_artist_mismatch(
            candidate, expected_artist
        ):
            continue
        duration = _track_duration_seconds(candidate)
        if duration is not None and duration > _MAX_TRACK_DURATION_SECONDS:
            continue
        try:
            score = float(candidate.get("ranking_score") or 0.0)
        except (TypeError, ValueError, OverflowError):
            score = 0.0
        if not (
            candidate.get("title_match") is True
            or candidate.get("artist_verified") is True
            or candidate.get("_catalog_confirmed") is True
            or score > 0.0
        ):
            continue
        url = canonicalize_track_url(candidate.get("url"))
        if url and url in seen_urls:
            continue
        if url:
            seen_urls.add(url)
        status = str(candidate.get("identity_status") or "").casefold()
        if candidate.get("_catalog_confirmed") is True:
            candidate["identity_status"] = "confirmed"
            if str(candidate.get("match_confidence") or "").casefold() != "high":
                candidate["match_confidence"] = "high"
        elif status not in {"confirmed", "alternative"}:
            candidate["identity_status"] = "uncertain"
            if str(candidate.get("match_confidence") or "").casefold() != "high":
                candidate["match_confidence"] = "medium"
        merged.append(candidate)
    return _deduplicate_primary_recordings(merged, dependencies)

def _provider_outcomes_are_degraded(provider_outcomes) -> bool:
    """Return whether any provider failed or returned a partial payload."""
    degraded_values = {
        "partial",
        "timeout",
        "rate_limited",
        "error",
        "cancelled",
    }
    return any(
        str(getattr(outcome.status, "value", outcome.status)).casefold()
        in degraded_values
        for outcome in provider_outcomes
    )


def _balance_consensus_provider_results(
    candidates: list[dict],
    max_results: int,
) -> list[dict]:
    """Order consensus results by confidence tier (✓ -> ~ -> ?) and balance SC/YT."""
    return _balance_primary_provider_results(candidates, max_results)


def _is_confirmed_cache_candidate(candidate: dict, query: str = "") -> bool:
    """Return whether cached identity is confirmed and matches the requested version."""
    if not isinstance(candidate, dict):
        return False
    metadata = sanitize_track_metadata(
        candidate.get("provider_title") or candidate.get("display_title") or candidate.get("title"),
        candidate.get("canonical_artist") or candidate.get("artist"),
    )
    version = candidate.get("version_type")
    if version in (None, "", "original_or_unspecified"):
        version = metadata.version_type
    requested_version = sanitize_track_metadata(
        query, preserve_parsed_artist=False
    ).version_type
    if version != "original_or_unspecified" and requested_version != version:
        return False
    if candidate.get("_catalog_confirmed") is True:
        return True
    identity_status = str(candidate.get("identity_status") or "").casefold()
    if identity_status == "confirmed":
        return True
    if identity_status in {"uncertain", "alternative"}:
        return False
    confidence = candidate.get("match_confidence")
    if isinstance(confidence, (int, float)) and not isinstance(confidence, bool):
        return confidence >= 0.80
    return str(confidence or "").casefold() == "high"


@dataclass(frozen=True)
class MusicSearchDependencies:
    """Capabilities required to run the primary audio-search cascade."""

    candidate_artist_in_title: Any
    candidate_has_explicit_artist_mismatch: Any
    candidate_title_matches: Any
    coerce_provider_outcome: Any
    invoke_provider_outcome: Any
    normalise_provider_track_identity: Any
    normalize_match_text: Any
    rank_raw_candidates: Any
    rank_music_results: Any
    search_executor: Any
    search_soundcloud: Any
    search_youtube: Any
    split_artist_title: Any
    submit_with_context: Any
    music_cache: Any
    provider_search_timeout: Any
    provider_search_grace: Any
    provider_outcome: Any
    provider_status: Any
    wait: Any = wait
    provider_is_available: Any = None
    get_music_cache: Any = None
    record_provider_failure: Any = None
    evaluate_candidate_identity: Any = None
    filter_unwanted_variants: Any = None
    artist_enricher: Any = None
    extract_candidate_metadata: Any = None
    track_identity_resolver: Any = None


class MusicSearch:
    """Coordinate concurrent provider searches and rank the resulting candidates."""

    def __init__(self, dependencies: MusicSearchDependencies) -> None:
        self._dependencies = dependencies

    def resolve_direct_track_url(
        self,
        url: str,
        source: str,
        cancel_event: threading.Event | None = None,
        *,
        deadline: float | None = None,
    ) -> dict | None:
        """Resolve one allow-listed URL through the injected metadata provider."""
        if not isinstance(url, str) or not is_allowed_direct_music_url(url, source):
            return None
        extractor = self._dependencies.extract_candidate_metadata
        if not callable(extractor):
            return None
        return extractor(
            {"url": url, "source": source},
            cancel_event,
            deadline=deadline,
        )

    def _enrich_candidates(
        self,
        candidates: list[dict],
        *,
        query: str,
        expected: dict | None,
        consensus: ConsensusTrackIdentity | None,
        lyric_query: bool,
        allow_external_lookup: bool,
        cancel_event: threading.Event | None,
        deadline: SearchDeadline | None = None,
    ) -> list[dict]:
        """Apply optional metadata enrichment without widening the search contract."""
        enricher = self._dependencies.artist_enricher
        method = getattr(enricher, "enrich_candidates", None)
        if not callable(method):
            return candidates
        try:
            enriched = method(
                candidates,
                query=query,
                expected=expected,
                consensus=consensus,
                lyric_query=lyric_query,
                allow_external_lookup=allow_external_lookup,
                cancel_event=cancel_event,
                deadline=deadline,
            )
            return enriched if isinstance(enriched, list) else candidates
        except Exception:
            logger.warning(
                "[MUSIC][ARTIST_ENRICHMENT][FAILED] lyric_query=%s",
                lyric_query,
                exc_info=True,
            )
            return candidates

    def _rank_raw_with_variant(
        self,
        raw_candidates: list[dict],
        query: str,
        *,
        expected: dict | None,
        max_results: int,
        cancel_event: threading.Event | None,
        variant_query: str,
    ) -> list[dict]:
        """Call the ranking port with the optional variant-query contract."""
        method = self._dependencies.rank_raw_candidates
        try:
            parameters = inspect.signature(method).parameters
        except (TypeError, ValueError):
            parameters = {}
        accepts_kwargs = any(
            parameter.kind is inspect.Parameter.VAR_KEYWORD
            for parameter in parameters.values()
        )
        kwargs = {
            "expected": expected,
            "max_results": max_results,
            "cancel_event": cancel_event,
        }
        if "variant_query" in parameters or accepts_kwargs:
            kwargs["variant_query"] = variant_query
        return method(raw_candidates, query, **kwargs)

    def _rank_with_consensus(
        self,
        raw_results: list[dict],
        query: str,
        *,
        consensus: ConsensusTrackIdentity,
        max_results: int,
        cancel_event: threading.Event | None,
    ) -> list[dict]:
        """Rank a wide pool and backfill providers missing from artist-confirmed results."""
        if not consensus.title or (cancel_event is not None and cancel_event.is_set()):
            return []
        expected = {"title": consensus.title}
        if consensus.artist:
            expected["artist"] = consensus.artist
        identity_query = f"{consensus.artist or ''} {consensus.title}".strip()
        internal_limit = max(max_results * 3, 15)
        ranked = self._rank_raw_with_variant(
            raw_results,
            identity_query,
            expected=expected,
            max_results=internal_limit,
            cancel_event=cancel_event,
            variant_query=query,
        )
        if not consensus.artist:
            ranked = [
                item for item in ranked
                if not is_literal_lyric_query_title(item, query)
            ]
            ranked = _backfill_relevant_candidates(
                ranked,
                raw_results,
                query,
                self._dependencies,
                max_results,
            )
            return _filter_long_duration_results(ranked, query)

        title_only = self._rank_raw_with_variant(
            raw_results,
            consensus.title,
            expected={"title": consensus.title},
            max_results=internal_limit,
            cancel_event=cancel_event,
            variant_query=query,
        )
        provider_counts = {"soundcloud": 0, "youtube": 0}
        for item in ranked:
            raw_title = (
                item.get("provider_title")
                or item.get("display_title")
                or item.get("title")
            )
            metadata = sanitize_track_metadata(
                raw_title,
                item.get("canonical_artist") or item.get("artist"),
            )
            version = (
                item.get("version_type")
                if item.get("version_type") not in (None, "", "original_or_unspecified")
                else metadata.version_type
            )
            is_confirmed_original = (
                version == "original_or_unspecified"
                and item.get("title_match") is True
                and (
                    str(item.get("identity_status") or "").casefold() == "confirmed"
                    or str(item.get("match_confidence") or "").casefold() == "high"
                )
            )
            if not is_confirmed_original:
                continue
            source = str(item.get("source") or "").casefold()
            url = str(item.get("url") or "").casefold()
            if "soundcloud" in source or "soundcloud.com" in url:
                provider_counts["soundcloud"] += 1
            elif "youtube" in source or "youtube.com" in url or "youtu.be/" in url:
                provider_counts["youtube"] += 1
        seen_urls = {
            canonicalize_track_url(item.get("url"))
            for item in ranked if isinstance(item, dict) and item.get("url")
        }
        for item in title_only:
            if not isinstance(item, dict) or is_literal_lyric_query_title(item, query):
                continue
            if self._dependencies.candidate_has_explicit_artist_mismatch(
                item, consensus.artist
            ):
                continue
            item_metadata = sanitize_track_metadata(
                item.get("provider_title") or item.get("display_title") or item.get("title")
            )
            expected_title = self._dependencies.normalize_match_text(consensus.title)
            actual_title = self._dependencies.normalize_match_text(
                item.get("canonical_title") or item_metadata.canonical_title
            )
            if (
                not clean_artist_name(
                    item.get("canonical_artist") or item.get("artist")
                )
                and actual_title == expected_title
            ):
                item["canonical_title"] = item_metadata.canonical_title
                item["display_title"] = item_metadata.display_title
                item["title"] = item_metadata.display_title
                item["canonical_artist"] = consensus.artist
                item["display_artist"] = consensus.artist
                item["artist"] = consensus.artist
                item["artist_verified"] = True
                item["artist_enriched_from"] = "consensus"
                item["title_match"] = True
                item_version = (
                    item.get("version_type")
                    if item.get("version_type") not in (None, "", "original_or_unspecified")
                    else item_metadata.version_type
                )
                item["match_confidence"] = (
                    "high"
                    if item_version == "original_or_unspecified"
                    else "medium"
                )
            source = str(item.get("source") or "").casefold()
            url = str(item.get("url") or "").casefold()
            provider = (
                "soundcloud"
                if "soundcloud" in source or "soundcloud.com" in url
                else "youtube"
                if "youtube" in source or "youtube.com" in url or "youtu.be/" in url
                else ""
            )
            provider_limit = (
                2 if provider == "soundcloud"
                else 3 if provider == "youtube"
                else 0
            )
            if not provider or provider_counts.get(provider, 0) >= provider_limit:
                continue
            canonical_url = canonicalize_track_url(item.get("url"))
            if canonical_url and canonical_url in seen_urls:
                continue
            if canonical_url:
                seen_urls.add(canonical_url)
            ranked.append(item)
            provider_counts[provider] += 1

        for item in ranked:
            raw_title = item.get("provider_title") or item.get("display_title") or item.get("title")
            metadata = sanitize_track_metadata(
                raw_title,
                item.get("canonical_artist") or item.get("artist"),
            )
            expected_title = self._dependencies.normalize_match_text(consensus.title)
            actual_title = self._dependencies.normalize_match_text(
                item.get("canonical_title") or metadata.canonical_title
            )
            if (
                not clean_artist_name(item.get("canonical_artist") or item.get("artist"))
                and actual_title == expected_title
                and not self._dependencies.candidate_has_explicit_artist_mismatch(
                    item, consensus.artist
                )
            ):
                item["canonical_title"] = metadata.canonical_title
                item["display_title"] = metadata.display_title
                item["title"] = metadata.display_title
                item["canonical_artist"] = consensus.artist
                item["display_artist"] = consensus.artist
                item["artist"] = consensus.artist
                item["artist_verified"] = True
                item["artist_enriched_from"] = "consensus"
                item["title_match"] = True
                item_version = (
                    item.get("version_type")
                    if item.get("version_type") not in (None, "", "original_or_unspecified")
                    else metadata.version_type
                )
                item["match_confidence"] = (
                    "high"
                    if item_version == "original_or_unspecified"
                    else "medium"
                )
            version = (
                item.get("version_type")
                if item.get("version_type") not in (None, "", "original_or_unspecified")
                else metadata.version_type
            )
            if (
                item.get("title_match") is True
                and str(item.get("match_confidence") or "").casefold() == "high"
                and version == "original_or_unspecified"
            ):
                item["identity_status"] = "confirmed"
            elif version != "original_or_unspecified" and str(
                item.get("identity_status") or ""
            ).casefold() == "confirmed":
                item["identity_status"] = "uncertain"
        ranked = _backfill_relevant_candidates(
            ranked,
            raw_results,
            query,
            self._dependencies,
            max_results,
            expected_artist=consensus.artist,
        )
        return _filter_long_duration_results(ranked, query)

    def _count_clean_consensus_originals(
        self,
        candidates: list[dict],
        consensus: ConsensusTrackIdentity,
    ) -> int:
        """Count distinct clean recordings of the consensus title."""
        expected_title = self._dependencies.normalize_match_text(consensus.title)
        seen: set[str] = set()
        count = 0
        for item in candidates:
            if not isinstance(item, dict):
                continue
            raw_title = str(item.get("provider_title") or item.get("title") or "")
            if classify_music_version(raw_title):
                continue
            title = str(item.get("title") or raw_title)
            normalized = self._dependencies.normalize_match_text(title)
            if normalized != expected_title and expected_title not in normalized:
                continue
            url = str(item.get("url") or "").strip().casefold().rstrip("/")
            identity = url or (
                f"{normalized}:{item.get('source') or ''}:{item.get('uploader') or ''}"
            )
            if identity in seen:
                continue
            seen.add(identity)
            count += 1
        return count

    def _finalize_lyric_query_results(
        self,
        raw_results: list[dict],
        ranked_results: list[dict],
        query: str,
        *,
        max_results: int,
        consensus: ConsensusTrackIdentity | None,
        cancel_event: threading.Event | None,
    ) -> list[dict]:
        """Apply the same consensus and literal-lyric guard to live and cached pools."""
        if cancel_event is not None and cancel_event.is_set():
            return []
        candidates = [
            item
            for item in (ranked_results or ())
            if isinstance(item, dict)
            and str(item.get("identity_status") or "").casefold() != "rejected"
        ]
        if (
            len(candidates) == 1
            and not _is_confirmed_cache_candidate(candidates[0], query)
            and not is_literal_lyric_singleton(candidates, query)
            and str(candidates[0].get("title") or "").strip()
        ):
            candidate = dict(candidates[0])
            candidate["identity_status"] = "uncertain"
            candidate["match_confidence"] = "medium"
            return [candidate]
        if consensus is not None:
            candidates = [
                item for item in candidates
                if not is_literal_lyric_query_title(item, query)
            ]
        else:
            candidates = [
                item for item in candidates
                if (
                    item.get("_catalog_confirmed") is True
                    or str(item.get("identity_status") or "").casefold() == "confirmed"
                    or item.get("title_match") is True
                    or float(item.get("ranking_score") or 0.0) >= 0.48
                )
            ]
            if is_literal_lyric_singleton(candidates, query):
                logger.info(
                    "[MUSIC][SEARCH][LITERAL_LYRIC_SINGLETON_REJECTED] query_len=%s",
                    len(query),
                )
                return []
        return candidates[:max_results]

    def _run_consensus_wave3(
        self,
        raw_results: list[dict],
        consensus: ConsensusTrackIdentity,
        *,
        max_results: int,
        cancel_event: threading.Event,
        execution: ProviderExecution,
        total_search_deadline: float,
        search_started_at: float,
        configured_provider_timeout: float,
        providers: tuple[str, ...] = ("SoundCloud", "YouTube"),
    ) -> tuple[list[dict], list[ProviderOutcome]]:
        """Run bounded consensus retries with a collaboration-safe SoundCloud query."""
        remaining = total_search_deadline - time.monotonic()
        if remaining < 3.5 or cancel_event.is_set() or not providers:
            return raw_results, []
        wave_query = f"{consensus.artist or ''} {consensus.title}".strip()
        soundcloud_queries = normalize_soundcloud_search_query(
            consensus.artist, consensus.title
        )
        provider_queries = {
            "SoundCloud": soundcloud_queries[0] if soundcloud_queries else wave_query,
            "YouTube": wave_query,
        }
        wave_deadline_at = min(total_search_deadline, time.monotonic() + 4.5)
        wave_deadline = SearchDeadline(wave_deadline_at)
        methods = {
            "SoundCloud": self._dependencies.search_soundcloud,
            "YouTube": self._dependencies.search_youtube,
        }
        provider_deadlines = {
            provider: provider_search_deadline(provider, wave_deadline)
            for provider in providers
            if provider in methods
        }
        futures = {
            provider: execution.track_provider_future(
                _submit_primary_provider(
                    self._dependencies,
                    provider,
                    methods[provider],
                    provider_queries[provider],
                    max_results,
                    cancel_event,
                    deadline=provider_deadlines[provider],
                ),
                deadline=provider_deadlines[provider].expires_at,
                provider=provider,
            )
            for provider in provider_deadlines
        }
        done, pending = execution.wait_for_provider_wave(
            futures,
            provider_deadlines,
        )
        if cancel_event.is_set():
            for future in pending:
                future.cancel()
            return raw_results, []
        for future in pending:
            if future.done():
                done.add(future)
            else:
                future.cancel()

        merged = list(raw_results)
        seen_urls = {
            canonicalize_track_url(item.get("url"))
            for item in merged if isinstance(item, dict) and item.get("url")
        }
        outcomes: list[ProviderOutcome] = []
        soundcloud_items: list[dict] = []
        for provider, future in futures.items():
            provider_query = provider_queries[provider]
            extra_items, outcome, _timed_out = read_primary_provider(
                future,
                provider,
                completed=future in done or future.done(),
                execution=execution,
                dependencies=self._dependencies,
                query=provider_query,
                deadline_seconds=wave_deadline_at - search_started_at,
            )
            outcomes.append(outcome)
            for item in extra_items:
                if not isinstance(item, dict):
                    continue
                normalized = self._dependencies.normalise_provider_track_identity(item)
                url = canonicalize_track_url(normalized.get("url"))
                if not url or url in seen_urls:
                    continue
                seen_urls.add(url)
                merged.append(normalized)
                if provider == "SoundCloud":
                    soundcloud_items.append(normalized)

        # A single title-only fallback is useful when SoundCloud does not
        # understand collaboration syntax. Never start it without 1.5s budget.
        if (
            "SoundCloud" in futures
            and soundcloud_queries
            and len(soundcloud_queries) > 1
            and time.monotonic() < total_search_deadline - 1.5
            and not cancel_event.is_set()
        ):
            expected_title = self._dependencies.normalize_match_text(consensus.title)
            has_relevant_title = any(
                self._dependencies.normalize_match_text(
                    sanitize_track_metadata(
                        item.get("provider_title") or item.get("title")
                    ).canonical_title
                ) == expected_title
                for item in soundcloud_items
            )
            if not has_relevant_title:
                fallback_deadline_at = min(
                    total_search_deadline, time.monotonic() + 1.25
                )
                fallback_deadline = SearchDeadline(fallback_deadline_at)
                fallback_provider_deadline = provider_search_deadline(
                    "SoundCloud", fallback_deadline
                )
                fallback_future = execution.track_provider_future(
                    _submit_primary_provider(
                        self._dependencies,
                        "SoundCloud",
                        self._dependencies.search_soundcloud,
                        soundcloud_queries[-1],
                        max_results,
                        cancel_event,
                        deadline=fallback_provider_deadline,
                    ),
                    deadline=fallback_provider_deadline.expires_at,
                    provider="SoundCloud",
                )
                fallback_done, _fallback_pending = execution.wait_for_providers(
                    (fallback_future,),
                    max(0.0, fallback_deadline_at - time.monotonic()),
                )
                if cancel_event.is_set():
                    fallback_future.cancel()
                    return merged, outcomes
                if fallback_future not in fallback_done and not fallback_future.done():
                    fallback_future.cancel()
                fallback_items, fallback_outcome, _timed_out = read_primary_provider(
                    fallback_future,
                    "SoundCloud",
                    completed=fallback_future in fallback_done or fallback_future.done(),
                    execution=execution,
                    dependencies=self._dependencies,
                    query=soundcloud_queries[-1],
                    deadline_seconds=fallback_deadline_at - search_started_at,
                )
                outcomes.append(fallback_outcome)
                for item in fallback_items:
                    if not isinstance(item, dict):
                        continue
                    normalized = self._dependencies.normalise_provider_track_identity(item)
                    url = canonicalize_track_url(normalized.get("url"))
                    if not url or url in seen_urls:
                        continue
                    seen_urls.add(url)
                    merged.append(normalized)
        return merged, outcomes

    def search(
        self,
        query: str,
        max_results: int = 5,
        cancel_event: threading.Event | None = None,
        expected: dict | None = None,
        cache_max_results: int | None = None,
        allow_unverified: bool = False,
        return_outcome: bool = False,
        progress_callback=None,
        lyric_query: bool = False,
    ) -> list[dict] | SearchResult[dict] | None:
        """Ищет треки на двух площадках параллельно."""
        if (
            not isinstance(max_results, int)
            or isinstance(max_results, bool)
            or max_results < 1
        ):
            raise ValueError("max_results must be positive")
        max_results = min(max_results, 5)
        cache_limit = max_results if cache_max_results is None else cache_max_results
        if (
            not isinstance(cache_limit, int)
            or isinstance(cache_limit, bool)
            or cache_limit < 1
        ):
            raise ValueError("cache_max_results must be positive")
        raw_pool_limit = 10 if lyric_query else cache_limit
        provider_cache_ns = f"audio_raw:v6:combined:lyric={int(lyric_query)}"
        if (
            not query
            or not query.strip()
            or (cancel_event is not None and cancel_event.is_set())
        ):
            return SearchResult() if return_outcome else None

        expected = (
            expected
            if expected is not None
            else self._dependencies.split_artist_title(query)
        )
        provider_query = query
        single_word_catalog_degraded = False
        tried_single_word_catalog = False
        identity_resolver = self._dependencies.track_identity_resolver
        resolve_single_word = getattr(
            identity_resolver, "resolve_single_word_title_with_status", None
        )
        catalog_identities = []
        is_single_word_without_explicit_pair = (
            len(query.split()) == 1
            and not (
                expected
                and expected.get("artist")
                and not (
                    not expected.get("title")
                    and self._dependencies.normalize_match_text(
                        expected.get("artist")
                    )
                    == self._dependencies.normalize_match_text(query)
                )
            )
        )
        if is_single_word_without_explicit_pair and callable(resolve_single_word):
            tried_single_word_catalog = True
            try:
                status_result = resolve_single_word(
                    query,
                    [],
                    deadline=SearchDeadline.after(1.5),
                )
                if (
                    isinstance(status_result, tuple)
                    and len(status_result) == 2
                    and isinstance(status_result[0], (list, tuple))
                    and isinstance(status_result[1], bool)
                ):
                    catalog_identities = list(status_result[0])
                    single_word_catalog_degraded = status_result[1]
            except Exception:
                single_word_catalog_degraded = True
                logger.warning(
                    "[MUSIC][IDENTITY][SINGLE_WORD_RESOLUTION_FAILED]",
                    exc_info=True,
                )
        if (
            not tried_single_word_catalog
            and not catalog_identities
            and not (expected and expected.get("title"))
            and callable(getattr(identity_resolver, "resolve_candidates", None))
            and len(query.split()) == 1
        ):
            try:
                catalog_identities = identity_resolver.resolve_candidates(
                    query,
                    [],
                    deadline=SearchDeadline.after(1.5),
                )
            except Exception:
                single_word_catalog_degraded = True
                logger.warning(
                    "[MUSIC][IDENTITY][SINGLE_WORD_RESOLUTION_FAILED]",
                    exc_info=True,
                )
        single_word_catalog_ambiguous = len(catalog_identities) > 1
        if catalog_identities and isinstance(catalog_identities[0], dict):
            identity = catalog_identities[0]
            resolved_artist = clean_artist_name(identity.get("artist"))
            resolved_title = str(identity.get("title") or "").strip()
            if (
                len(catalog_identities) == 1
                and identity.get("_single_word_title_match") is True
                and resolved_artist
                and resolved_title
            ):
                expected = {"artist": resolved_artist, "title": resolved_title}
                provider_query = f"{resolved_artist} {resolved_title}"
                single_word_catalog_degraded = False
                logger.info(
                    "[MUSIC][IDENTITY][SINGLE_WORD_RESOLVED] "
                    "catalog_artists=1 title=%r provider_query=resolved_pair",
                    resolved_title,
                )
            elif single_word_catalog_ambiguous:
                expected = {"title": resolved_title}
                provider_query = query
        if is_single_word_without_explicit_pair:
            # A one-word query is ambiguous by nature. iTunes is advisory only:
            # never replace the user's query or turn a catalogue guess into a
            # hard artist/title constraint for provider search.
            provider_query = query
            expected = None

        if len(query.split()) == 1 and not (
            catalog_identities
            and isinstance(catalog_identities[0], dict)
            and catalog_identities[0].get("_single_word_title_match") is True
        ):
            logger.info(
                "[MUSIC][IDENTITY][SINGLE_WORD_NO_EXACT_CATALOG_MATCH] "
                "query=%r degraded=%s",
                query,
                single_word_catalog_degraded,
            )

        cache_factory = self._dependencies.get_music_cache
        try:
            cache = (
                cache_factory()
                if callable(cache_factory)
                else self._dependencies.music_cache
            )
        except Exception:
            cache = None
            logger.warning(
                "[MUSIC][CACHE][INITIALIZE_FAILED] provider=audio",
                exc_info=True,
            )
        cache_query = " ".join(
            part
            for part in (
                "v2",
                query,
                str((expected or {}).get("artist") or ""),
                str((expected or {}).get("title") or ""),
            )
            if part
        )
        cached_raw_candidates_seen = False
        if cache is not None:
            get_search_outcome = getattr(cache, "get_search_outcome", None)
            try:
                cached_outcome = (
                    get_search_outcome(
                        provider_cache_ns,
                        cache_query,
                        raw_pool_limit,
                    )
                    if callable(get_search_outcome)
                    else None
                )
            except Exception:
                cached_outcome = None
                logger.warning(
                    "[MUSIC][CACHE][READ_FAILED] provider=audio outcome=true",
                    exc_info=True,
                )
            if (
                cached_outcome is not None
                and cached_outcome.status is DomainProviderStatus.EMPTY
            ):
                logger.info("[MUSIC][CACHE][NEGATIVE_HIT] provider=audio")
                return (
                    SearchResult(
                        outcome=ProviderOutcome.empty(
                            "audio", metadata={"cache_hit": True}
                        ),
                        metadata={"cache_hit": True, "providers": ()},
                    )
                    if return_outcome
                    else None
                )
            try:
                cached_raw = cache.get_search(
                    provider_cache_ns,
                    cache_query,
                    raw_pool_limit,
                )
            except Exception:
                cached_raw = None
                logger.warning(
                    "[MUSIC][CACHE][READ_FAILED] provider=audio raw=true",
                    exc_info=True,
                )
            if cached_raw is not None:
                cached_raw_candidates_seen = bool(cached_raw)
                cached_raw = [
                    apply_sanitized_metadata(item)
                    for item in cached_raw
                    if isinstance(item, dict)
                ]
                if cancel_event is not None and cancel_event.is_set():
                    return None
                consensus = (
                    extract_consensus_track_identity(cached_raw, query)
                    if lyric_query
                    else None
                )
                cached_raw = self._enrich_candidates(
                    cached_raw,
                    query=query,
                    expected=expected,
                    consensus=consensus,
                    lyric_query=lyric_query,
                    allow_external_lookup=False,
                    cancel_event=cancel_event,
                )
                if lyric_query and consensus is not None:
                    cached_results = self._rank_with_consensus(
                        cached_raw,
                        query,
                        consensus=consensus,
                        max_results=max_results,
                        cancel_event=cancel_event,
                    )
                elif single_word_catalog_degraded:
                    cached_ranked_pool = self._dependencies.rank_music_results(
                        cached_raw,
                        query,
                        expected=None,
                    )
                    cached_results = filter_catalog_degraded_single_word_candidates(
                        cached_ranked_pool or cached_raw,
                        query,
                        normalize=self._dependencies.normalize_match_text,
                        max_results=max_results,
                    )
                else:
                    cached_results = self._dependencies.rank_raw_candidates(
                        cached_raw,
                        query,
                        expected=expected,
                        max_results=max_results,
                        cancel_event=cancel_event,
                    )
                if lyric_query:
                    cached_results = self._finalize_lyric_query_results(
                        cached_raw,
                        cached_results,
                        query,
                        max_results=max_results,
                        consensus=consensus,
                        cancel_event=cancel_event,
                    )
                    marked_cached_results = []
                    for candidate in cached_results:
                        if not isinstance(candidate, dict):
                            marked_cached_results.append(candidate)
                            continue
                        identity_status = str(
                            candidate.get("identity_status") or ""
                        ).casefold()
                        if (
                            identity_status not in {"confirmed", "alternative"}
                            and candidate.get("_catalog_confirmed") is not True
                        ):
                            candidate = dict(candidate)
                            candidate["identity_status"] = "uncertain"
                            candidate["identity_reason"] = (
                                "direct_lyric_query_fallback"
                            )
                        marked_cached_results.append(candidate)
                    cached_results = marked_cached_results
                filter_variants = self._dependencies.filter_unwanted_variants
                if (
                    cached_results
                    and callable(filter_variants)
                    and not lyric_query
                ):
                    try:
                        cached_results = filter_variants(cached_results, query)
                    except Exception:
                        logger.warning(
                            "[MUSIC][CACHE][FILTER_FAILED] provider=audio",
                            exc_info=True,
                        )
                        cached_results = []
                cached_results = _filter_long_duration_results(
                    cached_results or [], query
                )
                weak_lyric_singleton = bool(
                    (lyric_query or allow_unverified)
                    and len(cached_results) == 1
                    and not _is_confirmed_cache_candidate(cached_results[0], query)
                )
                miss_reason = (
                    "weak_lyric_singleton"
                    if weak_lyric_singleton
                    else "no_relevant_candidates"
                )
                if cached_results and not weak_lyric_singleton:
                    cached_results = (
                        _balance_consensus_provider_results(
                            cached_results, max_results
                        )
                        if lyric_query and consensus is not None
                        else _balance_primary_provider_results(
                            cached_results, max_results
                        )
                    )
                    cache_metadata = {
                        "cache_hit": True,
                        "providers": (),
                    }
                    if return_outcome:
                        cache_outcome = ProviderOutcome.ok(
                            "audio",
                            cached_results,
                            metadata=cache_metadata,
                        )
                        return SearchResult(
                            primary=tuple(cached_results),
                            outcome=cache_outcome,
                            metadata=cache_metadata,
                        )
                    return cached_results
                logger.info(
                    "[MUSIC][CACHE][RAW_MISS] reason=%s",
                    miss_reason,
                )

        external_cancel_event = cancel_event
        if cancel_event is None:
            cancel_event = threading.Event()
        logger.info("[MUSIC][SEARCH][START] query_len=%s", len(query))

        search_started_at = time.monotonic()
        configured_provider_timeout = max(
            0.0,
            float(self._dependencies.provider_search_timeout),
        )
        # Sub-second values are an explicit test/operator override. Normal
        # searches use an 8s primary wave and a bounded 9s extension.
        if configured_provider_timeout < 1.0:
            primary_search_budget = configured_provider_timeout
            extension_budget = 0.0
        else:
            primary_search_budget = 8.0
            extension_budget = 8.0
        provider_search_grace = max(
            0.0,
            float(self._dependencies.provider_search_grace),
        )
        primary_search_deadline = search_started_at + primary_search_budget
        total_search_deadline = (
            primary_search_deadline + provider_search_grace + extension_budget
        )
        provider_deadline = SearchDeadline(primary_search_deadline)
        execution = ProviderExecution(
            self._dependencies,
            total_search_deadline,
            cancel_event,
            external_cancel_event,
        )

        provider_started_at = {
            "SoundCloud": search_started_at,
            "YouTube": search_started_at,
        }
        provider_fetch_limit = max(max_results, 5)
        primary_provider_deadlines = {
            provider: provider_search_deadline(provider, provider_deadline)
            for provider in ("SoundCloud", "YouTube")
        }
        primary_futures = {
            "SoundCloud": execution.track_provider_future(
                _submit_primary_provider(
                    self._dependencies,
                    "SoundCloud",
                    self._dependencies.search_soundcloud,
                    provider_query,
                    provider_fetch_limit,
                    cancel_event,
                    deadline=primary_provider_deadlines["SoundCloud"],
                ),
                deadline=primary_provider_deadlines["SoundCloud"].expires_at,
                provider="SoundCloud",
            ),
            "YouTube": execution.track_provider_future(
                _submit_primary_provider(
                    self._dependencies,
                    "YouTube",
                    self._dependencies.search_youtube,
                    provider_query,
                    provider_fetch_limit,
                    cancel_event,
                    deadline=primary_provider_deadlines["YouTube"],
                ),
                deadline=primary_provider_deadlines["YouTube"].expires_at,
                provider="YouTube",
            ),
        }

        progress_notified = False

        def notify_adaptive_extension() -> None:
            """Publish one best-effort progress update before the second wave."""
            nonlocal progress_notified
            if progress_notified or not callable(progress_callback):
                return
            progress_notified = True
            try:
                progress_callback()
            except Exception:
                logger.debug(
                    "[MUSIC][SEARCH][PROGRESS_NOTICE_FAILED]",
                    exc_info=True,
                )

        primary_done, was_cancelled = execution.wait_for_primary_providers(
            primary_futures.values(),
            primary_search_deadline,
            provider_search_grace,
        )
        if was_cancelled or cancel_event.is_set():
            for future in primary_futures.values():
                future.cancel()
            return None

        total_search_deadline = (
            min(
                search_started_at
                + primary_search_budget
                + provider_search_grace
                + extension_budget,
                time.monotonic() + extension_budget,
            )
            if extension_budget
            else primary_search_deadline + provider_search_grace
        )
        provider_deadline = SearchDeadline(total_search_deadline)

        def collect_wave_results(futures_by_provider, completed_futures, search_query):
            """Collect completed provider calls without classifying early timeouts."""
            collected = {"SoundCloud": [], "YouTube": []}
            for provider, future in futures_by_provider.items():
                if future not in completed_futures:
                    continue
                provider_results, _outcome, _timed_out = read_primary_provider(
                    future,
                    provider,
                    completed=True,
                    execution=execution,
                    dependencies=self._dependencies,
                    query=search_query,
                    deadline_seconds=total_search_deadline - search_started_at,
                )
                collected[provider].extend(provider_results)
            return collected

        primary_results = collect_wave_results(primary_futures, primary_done, provider_query)
        _first_raw, _first_normalized, first_valid, _first_selected = prepare_primary_results(
            primary_results["YouTube"],
            primary_results["SoundCloud"],
            query,
            expected,
            max_results,
            self._dependencies,
            allow_unverified=allow_unverified,
        )
        if single_word_catalog_degraded:
            ranked_first = self._dependencies.rank_music_results(
                _first_raw, query, expected=None
            )
            first_valid = filter_catalog_degraded_single_word_candidates(
                ranked_first or _first_raw,
                query,
                normalize=self._dependencies.normalize_match_text,
                max_results=max_results,
            )
        filter_variants = self._dependencies.filter_unwanted_variants
        if callable(filter_variants):
            try:
                first_valid = filter_variants(first_valid, query)
            except Exception:
                logger.warning(
                    "[MUSIC][SEARCH][WAVE_ONE_FILTER_FAILED]",
                    exc_info=True,
                )
                first_valid = []

        def provider_has_valid_candidates(items, provider):
            """Check that the filtered pool contains a result from this source."""
            provider_key = provider.casefold()
            for item in items:
                source = str(item.get("source") or "").casefold()
                url = str(item.get("url") or "").casefold()
                if provider_key in source:
                    return True
                if provider == "SoundCloud" and "soundcloud.com" in url:
                    return True
                if provider == "YouTube" and (
                    "youtube.com" in url or "youtu.be/" in url
                ):
                    return True
            return False

        extension_futures = {}
        all_done = set(primary_done)
        wave_two_query = query if lyric_query else provider_query.strip()
        if not lyric_query:
            wave_two_query = f"{provider_query.strip()} official audio"

        should_run_wave_two = (
            len(first_valid) < 5
            or not provider_has_valid_candidates(first_valid, "SoundCloud")
            or not provider_has_valid_candidates(first_valid, "YouTube")
        )
        if (
            should_run_wave_two
            and extension_budget > 0
            and time.monotonic() < total_search_deadline
        ):
            wave_two_providers: list[tuple[str, Any]] = []
            provider_wave_one_counts = {
                "SoundCloud": sum(
                    1 for item in first_valid
                    if "soundcloud" in str(item.get("source") or "").casefold()
                    or "soundcloud.com" in str(item.get("url") or "").casefold()
                ),
                "YouTube": sum(
                    1 for item in first_valid
                    if "youtube" in str(item.get("source") or "").casefold()
                    or "youtube.com" in str(item.get("url") or "").casefold()
                    or "youtu.be/" in str(item.get("url") or "").casefold()
                ),
            }
            provider_limits = {"SoundCloud": 2, "YouTube": 3}
            for provider, method in (
                ("SoundCloud", self._dependencies.search_soundcloud),
                ("YouTube", self._dependencies.search_youtube),
            ):
                if provider_wave_one_counts[provider] < provider_limits[provider]:
                    wave_two_providers.append((provider, method))

            if wave_two_providers:
                notify_adaptive_extension()
                extension_query = wave_two_query
                extension_provider_deadlines = {}
                for provider, method in wave_two_providers:
                    extension_provider_deadline = provider_search_deadline(
                        provider, provider_deadline
                    )
                    extension_provider_deadlines[provider] = extension_provider_deadline
                    extension_futures[provider] = execution.track_provider_future(
                        _submit_primary_provider(
                            self._dependencies,
                            provider,
                            method,
                            extension_query,
                            provider_fetch_limit,
                            cancel_event,
                            deadline=extension_provider_deadline,
                        ),
                        deadline=extension_provider_deadline.expires_at,
                        provider=provider,
                    )

                wave_two_done, wave_two_pending = execution.wait_for_provider_wave(
                    extension_futures,
                    extension_provider_deadlines,
                )
                all_done.update(wave_two_done)
                if cancel_event.is_set():
                    for future in (*primary_futures.values(), *extension_futures.values()):
                        future.cancel()
                    return None
                for future in wave_two_pending:
                    if future.done():
                        all_done.add(future)
                    else:
                        future.cancel()

        if cancel_event.is_set():
            return None

        all_done.update(
            future
            for future in (*primary_futures.values(), *extension_futures.values())
            if future.done()
        )
        provider_results = {"SoundCloud": [], "YouTube": []}
        provider_outcomes = []
        attempt_failure_outcomes = []
        timed_out_sources = []
        for provider in ("SoundCloud", "YouTube"):
            attempts = [(primary_futures[provider], provider_query)]
            if provider in extension_futures:
                attempts.append((extension_futures[provider], wave_two_query))
            attempt_outcomes = []
            for future, attempt_query in attempts:
                results, outcome, _timed_out = read_primary_provider(
                    future,
                    provider,
                    completed=future in all_done or future.done(),
                    execution=execution,
                    dependencies=self._dependencies,
                    query=attempt_query,
                    deadline_seconds=total_search_deadline - search_started_at,
                )
                provider_results[provider].extend(results)
                attempt_outcomes.append(outcome)
            for attempt_outcome in attempt_outcomes:
                attempt_status = str(
                    getattr(attempt_outcome.status, "value", attempt_outcome.status)
                ).casefold()
                if (
                    attempt_status in {"partial", "timeout", "rate_limited", "error"}
                    and attempt_outcome.error_type
                    not in {"CircuitBreakerOpen", "ProviderCooldown", "ExecutorRejected"}
                ):
                    attempt_failure_outcomes.append(attempt_outcome)
            if provider_results[provider]:
                partial_attempt = next(
                    (
                        outcome
                        for outcome in attempt_outcomes
                        if str(
                            getattr(outcome.status, "value", outcome.status)
                        ).casefold() == "partial"
                    ),
                    None,
                )
                provider_outcomes.append(
                    ProviderOutcome.partial(
                        provider,
                        provider_results[provider],
                        error_type=partial_attempt.error_type,
                        retryable=partial_attempt.retryable,
                    )
                    if partial_attempt is not None
                    else ProviderOutcome.ok(provider, provider_results[provider])
                )
            elif attempt_outcomes:
                final_attempt_outcome = attempt_outcomes[-1]
                provider_outcomes.append(final_attempt_outcome)
            if any(
                str(getattr(outcome.status, "value", outcome.status)).casefold()
                == "timeout"
                for outcome in attempt_outcomes
            ):
                timed_out_sources.append(provider)

        record_provider_failure = self._dependencies.record_provider_failure
        if callable(record_provider_failure):
            for outcome in attempt_failure_outcomes:
                record_provider_failure(outcome.provider, operation="search")

        youtube_results = provider_results["YouTube"]
        soundcloud_results = provider_results["SoundCloud"]
        _results, raw_results, _preliminary, final_results = prepare_primary_results(
            youtube_results,
            soundcloud_results,
            query,
            expected,
            max_results,
            self._dependencies,
            allow_unverified=allow_unverified,
        )
        unverified_fallback_pool = [
            dict(item) for item in raw_results if isinstance(item, dict)
        ]
        raw_results = [
            apply_sanitized_metadata(item)
            for item in raw_results
            if isinstance(item, dict)
        ]
        if catalog_identities:
            catalog_pairs = {
                (
                    self._dependencies.normalize_match_text(
                        clean_artist_name(identity.get("artist"))
                    ),
                    self._dependencies.normalize_match_text(identity.get("title")),
                ): identity
                for identity in catalog_identities
                if isinstance(identity, dict)
                and identity.get("_single_word_title_match") is True
            }
            if catalog_pairs:
                verified_results = []
                for candidate in raw_results:
                    artist_key = self._dependencies.normalize_match_text(
                        clean_artist_name(
                            candidate.get("canonical_artist") or candidate.get("artist")
                        )
                    )
                    title_key = self._dependencies.normalize_match_text(
                        candidate.get("canonical_title") or candidate.get("title")
                    )
                    catalog_identity = catalog_pairs.get((artist_key, title_key))
                    candidate = dict(candidate)
                    if catalog_identity is not None:
                        candidate["_catalog_confirmed"] = True
                        canonical_identity = catalog_identity.get("_canonical_identity")
                        if isinstance(canonical_identity, dict):
                            candidate["_canonical_identity"] = dict(canonical_identity)
                    elif is_single_word_without_explicit_pair:
                        candidate["identity_status"] = "uncertain"
                        candidate["match_confidence"] = "medium"
                        candidate["identity_reason"] = "single_word_catalog_soft_match"
                    verified_results.append(candidate)
                raw_results = verified_results
        consensus = (
            extract_consensus_track_identity(raw_results, query)
            if lyric_query
            else None
        )
        raw_results = self._enrich_candidates(
            raw_results,
            query=query,
            expected=expected,
            consensus=consensus,
            lyric_query=lyric_query,
            allow_external_lookup=True,
            cancel_event=cancel_event,
            deadline=provider_deadline,
        )

        if cancel_event.is_set():
            return None

        if raw_results and not cancel_event.is_set():
            if lyric_query and consensus is not None:
                logger.info(
                    "[MUSIC][CONSENSUS][EXTRACTED] votes=%s providers=%s uploaders=%s clean_count=%s has_artist=%s title_len=%s",
                    consensus.votes,
                    consensus.providers,
                    consensus.uploaders,
                    consensus.clean_original_count,
                    bool(consensus.artist),
                    len(consensus.title),
                )
                ranked_results = self._rank_with_consensus(
                    raw_results,
                    query,
                    consensus=consensus,
                    max_results=max_results,
                    cancel_event=cancel_event,
                )
            elif is_single_word_without_explicit_pair:
                ranked_pool = self._dependencies.rank_music_results(
                    raw_results,
                    query,
                    expected=None,
                )
                ranked_results = filter_catalog_degraded_single_word_candidates(
                    ranked_pool or raw_results,
                    query,
                    normalize=self._dependencies.normalize_match_text,
                    max_results=max_results,
                )
                if callable(self._dependencies.filter_unwanted_variants):
                    try:
                        ranked_results = self._dependencies.filter_unwanted_variants(
                            ranked_results, query
                        )
                    except Exception:
                        logger.warning(
                            "[MUSIC][SEARCH][DEGRADED_SINGLE_WORD_FILTER_FAILED]",
                            exc_info=True,
                        )
                        ranked_results = []
            else:
                ranked_results = self._dependencies.rank_raw_candidates(
                    raw_results,
                    query,
                    expected=expected,
                    max_results=max_results,
                    cancel_event=cancel_event,
                )
                # If an unverified single-word query had an incidental iTunes title
                # collision (no audio results matched that title), recover matching
                # artist tracks from the provider pool without dropping valid hits.
                if (
                    not ranked_results
                    and is_single_word_without_explicit_pair
                    and expected
                    and expected.get("title")
                    and not expected.get("artist")
                ):
                    artist_fallback_pool = self._dependencies.rank_music_results(
                        raw_results,
                        query,
                        expected={"artist": query},
                    )
                    ranked_results = filter_catalog_degraded_single_word_candidates(
                        artist_fallback_pool or raw_results,
                        query,
                        normalize=self._dependencies.normalize_match_text,
                        max_results=max_results,
                    )
                    if ranked_results and callable(
                        self._dependencies.filter_unwanted_variants
                    ):
                        try:
                            ranked_results = (
                                self._dependencies.filter_unwanted_variants(
                                    ranked_results, query
                                )
                            )
                        except Exception:
                            ranked_results = []
            if allow_unverified:
                filter_variants = self._dependencies.filter_unwanted_variants
                if callable(filter_variants):
                    try:
                        filtered_raw_results = filter_variants(
                            unverified_fallback_pool,
                            query,
                        )
                        if ranked_results:
                            ranked_results = filter_variants(ranked_results, query)
                        else:
                            ranked_results = [
                                apply_sanitized_metadata(item)
                                for item in filtered_raw_results
                                if isinstance(item, dict)
                            ]
                    except Exception:
                        logger.warning(
                            "[MUSIC][SEARCH][UNVERIFIED_FALLBACK_FILTER_FAILED]",
                            exc_info=True,
                        )
                        ranked_results = []
                else:
                    ranked_results = []
                ranked_results = ranked_results[:max_results]
            if raw_results and len(ranked_results or []) < max_results:
                ranked_results = _backfill_relevant_candidates(
                    ranked_results or [],
                    raw_results,
                    query,
                    self._dependencies,
                    max_results,
                    expected_artist=consensus.artist if lyric_query and consensus else None,
                )
            final_results = (
                (
                    _balance_consensus_provider_results(ranked_results, max_results)
                    if lyric_query and consensus is not None
                    else _balance_primary_provider_results(ranked_results, max_results)
                )
                if ranked_results
                else None
            )

            if lyric_query and consensus is not None:
                provider_original_counts = {"SoundCloud": 0, "YouTube": 0}
                for provider in provider_original_counts:
                    provider_candidates = [
                        item
                        for item in ranked_results
                        if (
                            (
                                str(item.get("identity_status") or "").casefold()
                                == "confirmed"
                                or item.get("_catalog_confirmed") is True
                            )
                            and (
                                provider.casefold()
                                in str(item.get("source") or "").casefold()
                                or (
                                    provider == "SoundCloud"
                                    and "soundcloud.com"
                                    in str(item.get("url") or "").casefold()
                                )
                                or (
                                    provider == "YouTube"
                                    and (
                                        "youtube.com"
                                        in str(item.get("url") or "").casefold()
                                        or "youtu.be/"
                                        in str(item.get("url") or "").casefold()
                                    )
                                )
                            )
                        )
                    ]
                    provider_original_counts[provider] = (
                        self._count_clean_consensus_originals(
                            provider_candidates, consensus
                        )
                    )
                missing_providers = tuple(
                    provider
                    for provider, count in provider_original_counts.items()
                    if count == 0
                )
                has_confirmed_provider = any(
                    count >= 1 for count in provider_original_counts.values()
                )
                remaining_for_wave3 = total_search_deadline - time.monotonic()
                if (
                    consensus is not None
                    and len(missing_providers) == 1
                    and has_confirmed_provider
                    and remaining_for_wave3 >= 3.5
                    and not cancel_event.is_set()
                ):
                    wave3_raw, wave3_outcomes = self._run_consensus_wave3(
                        raw_results,
                        consensus,
                        max_results=max_results,
                        cancel_event=cancel_event,
                        execution=execution,
                        total_search_deadline=total_search_deadline,
                        search_started_at=search_started_at,
                        configured_provider_timeout=configured_provider_timeout,
                        providers=missing_providers,
                    )
                    provider_outcomes.extend(wave3_outcomes)
                    record_wave3_failure = self._dependencies.record_provider_failure
                    if callable(record_wave3_failure):
                        for wave3_outcome in wave3_outcomes:
                            status = str(
                                getattr(
                                    wave3_outcome.status,
                                    "value",
                                    wave3_outcome.status,
                                )
                            ).casefold()
                            if (
                                status in {"partial", "timeout", "rate_limited", "error"}
                                and wave3_outcome.error_type not in {
                                    "CircuitBreakerOpen",
                                    "ExecutorRejected",
                                }
                            ):
                                record_wave3_failure(
                                    wave3_outcome.provider,
                                    operation="search",
                                )
                    if cancel_event.is_set():
                        return None
                    if wave3_raw is not raw_results:
                        raw_results = self._enrich_candidates(
                            wave3_raw,
                            query=query,
                            expected=expected,
                            consensus=consensus,
                            lyric_query=lyric_query,
                            allow_external_lookup=False,
                            cancel_event=cancel_event,
                        )
                        ranked_results = self._rank_with_consensus(
                            raw_results,
                            query,
                            consensus=consensus,
                            max_results=max_results,
                            cancel_event=cancel_event,
                        )
                        final_results = (
                            _balance_consensus_provider_results(
                                ranked_results, max_results
                            )
                            if ranked_results
                            else None
                        )
            if lyric_query:
                final_results = self._finalize_lyric_query_results(
                    raw_results,
                    final_results or [],
                    query,
                    max_results=max_results,
                    consensus=consensus,
                    cancel_event=cancel_event,
                ) or None

        if lyric_query and final_results:
            marked_results = []
            for candidate in final_results:
                if not isinstance(candidate, dict):
                    marked_results.append(candidate)
                    continue
                identity_status = str(
                    candidate.get("identity_status") or ""
                ).casefold()
                if (
                    identity_status not in {"confirmed", "alternative"}
                    and candidate.get("_catalog_confirmed") is not True
                ):
                    candidate = dict(candidate)
                    candidate["identity_status"] = "uncertain"
                    candidate["identity_reason"] = "direct_lyric_query_fallback"
                marked_results.append(candidate)
            final_results = marked_results
            if len(final_results) == 1:
                candidate = final_results[0]
                identity_status = str(
                    candidate.get("identity_status") or ""
                ).casefold()
                if (
                    identity_status not in {"confirmed", "alternative"}
                    and candidate.get("_catalog_confirmed") is not True
                    and not _is_confirmed_cache_candidate(candidate, query)
                ):
                    probable_candidate = dict(candidate)
                    probable_candidate["identity_status"] = "uncertain"
                    probable_candidate["match_confidence"] = "medium"
                    final_results = [probable_candidate]
        elif lyric_query and not final_results:
            logger.info(
                "[MUSIC][SEARCH][LYRIC_CANDIDATES_INSUFFICIENT] count=0"
            )

        if cancel_event.is_set():
            return None

        if final_results:
            final_results = _filter_long_duration_results(final_results, query) or None

        has_provider_failure = _provider_outcomes_are_degraded(
            [*provider_outcomes, *attempt_failure_outcomes]
        )
        if has_provider_failure:
            logger.info(
                "[MUSIC][CACHE][WRITE_SKIPPED] reason=provider_degraded outcomes=%s",
                ",".join(
                    f"{outcome.provider}:{getattr(outcome.status, 'value', outcome.status)}"
                    for outcome in [*provider_outcomes, *attempt_failure_outcomes]
                ),
            )
        cache_candidates = _balance_primary_provider_results(
            _deduplicate_primary_recordings(
                [dict(item) for item in raw_results if isinstance(item, dict)],
                self._dependencies,
            ),
            raw_pool_limit,
        )
        weak_lyric_singleton = bool(
            final_results
            and len(final_results) <= 1
            and not _is_confirmed_cache_candidate(final_results[0], query)
        )
        if (
            cache_candidates
            and cache is not None
            and not has_provider_failure
            and not weak_lyric_singleton
        ):
            cache.set_search(
                provider_cache_ns,
                cache_query,
                raw_pool_limit,
                cache_candidates[:raw_pool_limit],
            )
        elif (
            cache is not None
            and not raw_results
            and not cached_raw_candidates_seen
            and not final_results
            and not has_provider_failure
            and provider_outcomes
            and all(
                getattr(outcome.status, "value", outcome.status) == "empty"
                for outcome in provider_outcomes
            )
        ):
            set_negative_search = getattr(cache, "set_negative_search", None)
            if callable(set_negative_search):
                try:
                    set_negative_search(
                        provider_cache_ns,
                        cache_query,
                        status=DomainProviderStatus.EMPTY,
                        ttl_seconds=240,
                    )
                except Exception:
                    logger.warning(
                        "[MUSIC][CACHE][WRITE_FAILED] provider=audio outcome=empty",
                        exc_info=True,
                    )

        result_count = len(final_results) if final_results else 0
        log_search_summary(
            provider_outcomes,
            provider_started_at=provider_started_at,
            search_started_at=search_started_at,
            timed_out_sources=timed_out_sources,
            result_count=result_count,
            query=query,
            dependencies=self._dependencies,
        )
        if not return_outcome:
            return final_results
        provider_metadata = {
            "partial_degraded": has_provider_failure,
            "providers": tuple(
                {
                    "provider": outcome.provider,
                    "outcome": str(
                        getattr(outcome.status, "value", outcome.status)
                    ),
                }
                for outcome in provider_outcomes
            ),
        }
        if final_results:
            outcome = (
                ProviderOutcome.partial(
                    "audio",
                    final_results,
                    error_type="ProviderDegraded" if has_provider_failure else None,
                    retryable=has_provider_failure,
                    metadata=provider_metadata,
                )
                if has_provider_failure
                else ProviderOutcome.ok("audio", final_results, metadata=provider_metadata)
            )
        elif has_provider_failure:
            outcome = ProviderOutcome.failure(
                "audio",
                DomainProviderStatus.ERROR,
                error_type="ProviderUnavailable",
                retryable=True,
                metadata=provider_metadata,
            )
        else:
            outcome = ProviderOutcome.empty("audio", metadata=provider_metadata)
        return SearchResult(
            primary=tuple(final_results or ()),
            outcome=outcome,
            metadata=provider_metadata,
        )
