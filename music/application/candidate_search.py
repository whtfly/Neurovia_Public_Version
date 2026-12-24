"""Lyrics candidate search orchestration and typed result adaptation."""

from __future__ import annotations

import logging
import math
import threading
import time
from concurrent.futures import FIRST_COMPLETED, wait
from typing import Callable

from music.application.candidate_provider_search import CandidateProviderSearch
from music.application.candidate_search_dependencies import CandidateSearchDependencies
from music.domain.results.search_result import SearchResult

logger = logging.getLogger("music.provider")


def _cascade_status(
    *,
    displayed_count: int,
    found_count: int,
    degraded_paths: list[str],
    timed_out_paths: list[str],
) -> str:
    """Classify the cascade from observed results, not only merged candidates."""
    if displayed_count:
        return "partial" if degraded_paths else "success"
    if found_count:
        return "filtered"
    if timed_out_paths:
        return "timeout"
    if degraded_paths:
        return "error"
    return "no_accepted_results"


class CandidateSearch:
    """Coordinate candidate discovery through explicit application dependencies."""

    def __init__(self, dependencies: CandidateSearchDependencies) -> None:
        self._dependencies = dependencies

    def search_candidates_with_fallback(
        self,
        candidates: list[dict],
        query: str,
        max_results: int = 5,
        cancel_event: threading.Event | None = None,
        progress_callback: Callable[[], None] | None = None,
    ) -> list[dict] | None:
        """Run lyric-candidate and original-query discovery concurrently in one budget.

        The direct path is reserved for a single or weakly verified lyric result,
        where uncertain Genius matching must not block audio discovery.
        """
        if (
            not isinstance(max_results, int)
            or isinstance(max_results, bool)
            or max_results < 1
        ):
            raise ValueError("max_results must be positive")
        if cancel_event is not None and cancel_event.is_set():
            return None
        search_started_at = time.monotonic()
        deadline = self._dependencies.search_deadline.after(
            self._dependencies.candidate_search_timeout + 1.0
        )
        identity_resolver = self._dependencies.track_identity_resolver
        if identity_resolver is not None:
            try:
                candidates = identity_resolver.resolve_candidates(
                    query,
                    candidates,
                    deadline=deadline.child(min(5.0, deadline.remaining_seconds())),
                )
            except Exception as exc:
                # Identity enrichment is optional: provider failure must not prevent
                # the existing lyric/audio discovery path from running.
                logger.warning(
                    "[MUSIC][IDENTITY][RESOLVER_FAILED] error=%s",
                    type(exc).__name__,
                    exc_info=True,
                )
        operation_cancel = threading.Event()
        futures = {}
        completion_lock = threading.Lock()
        completion_times: dict[object, float] = {}
        completion_events: dict[object, threading.Event] = {}

        def track_completion(future):
            """Record when a branch Future becomes terminal, including late results."""
            completed = threading.Event()
            completion_events[future] = completed

            def mark_completed(done_future) -> None:
                with completion_lock:
                    completion_times[done_future] = time.monotonic()
                completed.set()

            future.add_done_callback(mark_completed)
            return future

        degraded_paths: list[str] = []
        timed_out_paths: list[str] = []
        try:
            candidate_kwargs = (
                {"progress_callback": progress_callback}
                if progress_callback is not None
                else {}
            )
            future = self._dependencies.submit_with_context(
                self._dependencies.search_executor,
                self._dependencies.search_lyrics_candidates or self.search_candidates,
                candidates,
                max_results,
                operation_cancel,
                **candidate_kwargs,
            )
            futures[track_completion(future)] = "lyrics_candidates"
        except Exception as exc:
            degraded_paths.append("lyrics_candidates")
            logger.warning(
                "[MUSIC][AUDIO][FALLBACK_SUBMIT_FAILED] path=lyrics_candidates error=%s",
                type(exc).__name__,
            )
        # A direct search is useful when lyrics resolution produced no more than
        # one candidate or when at least one returned candidate is weakly matched.
        # Running it for an already strong multi-candidate resolution only adds
        # provider traffic and another ambiguous result set to reconcile.
        direct_fallback_needed = self._needs_direct_query_fallback(candidates)
        logger.info(
            "[MUSIC][AUDIO][CASCADE_START] lyric_candidates=%s "
            "direct_fallback=%s timeout_seconds=%.1f",
            len(candidates),
            direct_fallback_needed,
            self._dependencies.candidate_search_timeout + 1.0,
        )
        if direct_fallback_needed:
            try:
                future = self._dependencies.submit_with_context(
                    self._dependencies.search_executor,
                    self._dependencies.search_with_discovery,
                    query,
                    max_results,
                    operation_cancel,
                )
                futures[track_completion(future)] = "original_query"
            except Exception as exc:
                degraded_paths.append("original_query")
                logger.warning(
                    "[MUSIC][AUDIO][FALLBACK_SUBMIT_FAILED] "
                    "path=original_query error=%s",
                    type(exc).__name__,
                )
        else:
            logger.debug(
                "[MUSIC][AUDIO][FALLBACK_SKIPPED] "
                "reason=strong_lyrics_resolution candidates=%s",
                len(candidates),
            )

        pending = set(futures)
        early_completed_paths: set[str] = set()
        candidate_future = next(
            (
                future
                for future, label in futures.items()
                if label == "lyrics_candidates"
            ),
            None,
        )
        while pending and not deadline.expired():
            if cancel_event is not None and cancel_event.is_set():
                operation_cancel.set()
                break
            _, pending = wait(
                pending,
                timeout=min(0.2, deadline.remaining_seconds()),
                return_when=FIRST_COMPLETED,
            )
            if candidate_future is None or not candidate_future.done():
                continue
            completion_events[candidate_future].wait()
            with completion_lock:
                candidate_completed_at = completion_times.get(candidate_future)
            if (
                candidate_completed_at is None
                or candidate_completed_at > deadline.expires_at
            ):
                continue
            try:
                candidate_branch_results = candidate_future.result()
            except Exception:
                continue
            enough_confirmed_results = (
                isinstance(candidate_branch_results, (list, tuple))
                and len(candidate_branch_results) >= max_results
                and all(
                    isinstance(item, dict)
                    and item.get("identity_status") == "confirmed"
                    for item in candidate_branch_results[:max_results]
                )
            )
            if not enough_confirmed_results:
                continue

            # The lyrics-derived branch already produced the requested number
            # of identity-confirmed results. A slower raw-query fallback cannot
            # improve the required result count, so stop it cooperatively.
            operation_cancel.set()
            for future in pending:
                early_completed_paths.add(futures[future])
                future.cancel()
            pending.clear()
            logger.info(
                "[MUSIC][AUDIO][CASCADE_EARLY_COMPLETE] results=%s "
                "cancelled_paths=%s duration_ms=%.1f",
                min(len(candidate_branch_results), max_results),
                ",".join(sorted(early_completed_paths)) or "none",
                (time.monotonic() - search_started_at) * 1000,
            )
            break
        if cancel_event is not None and cancel_event.is_set():
            operation_cancel.set()
            cancelled_paths = []
            for future in pending:
                cancelled_paths.append(futures[future])
                future.cancel()
            logger.info(
                "[MUSIC][AUDIO][CASCADE_CANCELLED] pending_paths=%s duration_ms=%.1f",
                ",".join(cancelled_paths) or "none",
                (time.monotonic() - search_started_at) * 1000,
            )
            return None
        if deadline.expired():
            # Future.cancel() cannot stop an already running worker; signal both
            # branches cooperatively before releasing the caller's stage slot.
            operation_cancel.set()
            logger.warning(
                "[MUSIC][AUDIO][CASCADE_DEADLINE] pending_paths=%s duration_ms=%.1f",
                ",".join(futures[future] for future in pending) or "none",
                (time.monotonic() - search_started_at) * 1000,
            )
        for future in pending:
            if not future.done():
                future.cancel()

        candidate_results: list[dict] = []
        direct_results: list[dict] = []
        for future, label in futures.items():
            if label in early_completed_paths and (
                not future.done() or future.cancelled()
            ):
                continue
            completed_at = None
            if future.done():
                completion_events[future].wait()
                with completion_lock:
                    completed_at = completion_times.get(future)
            if completed_at is None or completed_at > deadline.expires_at:
                degraded_paths.append(label)
                timed_out_paths.append(label)
                logger.warning(
                    "[MUSIC][AUDIO][FALLBACK_TIMEOUT] path=%s "
                    "deadline_expired=%s future_running=%s",
                    label,
                    deadline.expired(),
                    future.running(),
                )
                continue
            try:
                branch_results = future.result()
                if branch_results is None:
                    continue
                if isinstance(branch_results, SearchResult):
                    provider_metadata = branch_results.metadata
                    branch_items = branch_results.items
                else:
                    provider_metadata = getattr(branch_results, "provider_metadata", None)
                    branch_items = branch_results
                if not isinstance(branch_items, (list, tuple)):
                    degraded_paths.append(label)
                    logger.warning(
                        "[MUSIC][AUDIO][FALLBACK_INVALID_RESULT] path=%s type=%s",
                        label,
                        type(branch_results).__name__,
                    )
                    continue
                if label == "original_query" and isinstance(provider_metadata, dict):
                    provider_outcomes = provider_metadata.get("providers", ())
                    degraded = bool(provider_metadata.get("partial_degraded")) or any(
                        isinstance(provider, dict)
                        and provider.get("outcome")
                        in {
                            "partial",
                            "timeout",
                            "rate_limited",
                            "error",
                            "cancelled",
                        }
                        for provider in provider_outcomes
                    )
                    timed_out = any(
                        isinstance(provider, dict)
                        and provider.get("outcome") == "timeout"
                        for provider in provider_outcomes
                    )
                    if degraded and label not in degraded_paths:
                        degraded_paths.append(label)
                    if timed_out and label not in timed_out_paths:
                        timed_out_paths.append(label)
                valid_results = [
                    item for item in branch_items if isinstance(item, dict)
                ]
                if len(valid_results) != len(branch_items):
                    degraded_paths.append(label)
                    logger.warning(
                        "[MUSIC][AUDIO][FALLBACK_INVALID_ITEMS] path=%s dropped=%s",
                        label,
                        len(branch_items) - len(valid_results),
                    )
                target = (
                    candidate_results
                    if label == "lyrics_candidates"
                    else direct_results
                )
                target.extend(valid_results)
            except Exception:
                degraded_paths.append(label)
                logger.exception("[MUSIC][AUDIO][FALLBACK_ERROR] path=%s", label)

        def _ranking_score(item: dict, source: str) -> float:
            try:
                score = float(item.get("ranking_score") or 0.0)
            except (TypeError, ValueError, OverflowError):
                score = 0.0
            if not math.isfinite(score):
                score = 0.0
            if source == "original_query":
                if item.get("identity_status") in {"uncertain", "alternative"}:
                    score -= 0.12
                elif not item.get("title_match"):
                    score -= 0.05
            else:
                score += 0.02
            return score

        ranked_lyrics = sorted(
            candidate_results,
            key=lambda item: _ranking_score(item, "lyrics_candidates"),
            reverse=True,
        )
        # When the lyrics-derived audio branch found no selectable result, a
        # direct raw-lyric hit must still prove its identity against the already
        # verified Genius candidates. Do not promote generic query relevance.
        # Raw lyric-fragment relevance is never sufficient identity proof.
        # Confirm every uncertain direct result against the independently
        # verified lyric candidates, even when the lyrics provider branch
        # returned some results before timing out.
        identity_confirmed = 0
        identity_rejected = 0
        for item in direct_results:
            if item.get("identity_status") == "uncertain":
                confirmed = self._dependencies.confirm_uncertain_direct_result(
                    item, candidates
                )
                if confirmed:
                    identity_confirmed += 1
                else:
                    identity_rejected += 1
        if direct_results:
            logger.info(
                "[MUSIC][AUDIO][IDENTITY_SUMMARY] direct=%s confirmed=%s rejected=%s",
                len(direct_results),
                identity_confirmed,
                identity_rejected,
            )

        # Direct discovery has a reserved slot, but only results with a
        # confirmed identity can enter the selectable list.
        ranked_direct = sorted(
            (
                item
                for item in direct_results
                if item.get("identity_status") == "confirmed"
            ),
            key=lambda item: _ranking_score(item, "original_query"),
            reverse=True,
        )
        direct_quota = min(1, len(ranked_direct), max_results)
        candidate_quota = max(0, max_results - direct_quota)
        prioritized_results = [
            *ranked_lyrics[:candidate_quota],
            *ranked_direct[:direct_quota],
            *ranked_lyrics[candidate_quota:],
            *ranked_direct[direct_quota:],
        ]
        merged: list[dict] = []
        seen_urls: set[str] = set()
        seen_identities: set[tuple[str, str, int | None, str]] = set()
        for item in prioritized_results:
            canonical_url = self._dependencies.canonical_music_fallback_url(item)
            artist_key = self._dependencies.normalize_match_text(
                item.get("artist") or ""
            )
            title_key = self._dependencies.normalize_match_text(item.get("title") or "")
            try:
                duration = float(item.get("duration") or 0)
                duration_bucket = round(duration / 5) if duration > 0 else None
            except (TypeError, ValueError, OverflowError):
                duration_bucket = None
            version_type = (
                str(item.get("version_type") or "original_or_unspecified")
                .strip()
                .casefold()
            )
            if version_type == "original":
                version_type = "original_or_unspecified"
            identity_key = (artist_key, title_key, duration_bucket, version_type)
            if (
                not canonical_url
                or canonical_url in seen_urls
                or (artist_key and title_key and identity_key in seen_identities)
            ):
                continue
            seen_urls.add(canonical_url)
            if artist_key and title_key:
                seen_identities.add(identity_key)
            merged.append(item)
            if len(merged) >= max_results:
                break
        if cancel_event is not None and cancel_event.is_set():
            operation_cancel.set()
            return None

        filtered_results = (
            self._dependencies.filter_unwanted_variants(merged, query) or []
        )
        if cancel_event is not None and cancel_event.is_set():
            operation_cancel.set()
            return None

        found_count = len(candidate_results) + len(direct_results)
        ranked_count = len(ranked_lyrics) + len(ranked_direct)
        cascade_status = _cascade_status(
            displayed_count=len(filtered_results),
            found_count=found_count,
            degraded_paths=degraded_paths,
            timed_out_paths=timed_out_paths,
        )
        logger.info(
            "[MUSIC][AUDIO][CASCADE_COMPLETE] outcome=%s "
            "lyrics_candidates=%s direct_candidates=%s found=%s ranked=%s "
            "eligible=%s displayed=%s degraded_paths=%s timed_out_paths=%s duration_ms=%.1f",
            cascade_status,
            len(candidate_results),
            len(direct_results),
            found_count,
            ranked_count,
            len(prioritized_results),
            len(filtered_results),
            ",".join(degraded_paths) or "none",
            ",".join(timed_out_paths) or "none",
            (time.monotonic() - search_started_at) * 1000,
        )
        return filtered_results or None

    @staticmethod
    def _needs_direct_query_fallback(candidates: list[dict]) -> bool:
        """Return whether original-query discovery can add useful identity evidence."""
        if not candidates:
            return True

        if len(candidates) == 1 and not candidates[0].get("_catalog_confirmed"):
            return True

        for candidate in candidates:
            if candidate.get("_catalog_confirmed"):
                continue
            try:
                match_score = float(candidate.get("_match_score") or 0.0)
            except (AttributeError, TypeError, ValueError, OverflowError):
                return True
            if not math.isfinite(match_score) or not 0.9 <= match_score <= 1.0:
                return True
        return False

    def search_candidates(
        self,
        candidates: list[dict],
        max_results: int = 5,
        cancel_event: threading.Event | None = None,
        progress_callback: Callable[[], None] | None = None,
    ) -> list[dict] | None:
        """Delegate concurrent provider search to its focused application component."""
        return CandidateProviderSearch(
            self._dependencies.provider_search
        ).search_candidates(
            candidates,
            max_results=max_results,
            cancel_event=cancel_event,
            progress_callback=progress_callback,
        )

    def search_candidates_result(
        self,
        candidates: list[dict],
        max_results: int = 5,
        cancel_event: threading.Event | None = None,
        progress_callback: Callable[[], None] | None = None,
    ) -> SearchResult[dict]:
        """Typed counterpart to the legacy list-returning candidate search."""
        candidate_kwargs = (
            {"progress_callback": progress_callback}
            if progress_callback is not None
            else {}
        )
        items = (
            self.search_candidates(
                candidates,
                max_results=max_results,
                cancel_event=cancel_event,
                **candidate_kwargs,
            )
            or []
        )
        primary = tuple(
            item for item in items if item.get("identity_status") == "confirmed"
        )
        alternatives = tuple(
            item
            for item in items
            if item.get("identity_status") in {"alternative", "uncertain"}
        )
        if primary:
            outcome = self._dependencies.typed_provider_outcome.ok(
                "lyrics-candidate-audio", primary
            )
        elif alternatives:
            outcome = self._dependencies.typed_provider_outcome.partial(
                "lyrics-candidate-audio",
                alternatives,
                error_type="NoConfidentPrimaryMatches",
            )
        else:
            outcome = self._dependencies.typed_provider_outcome.empty(
                "lyrics-candidate-audio"
            )
        return SearchResult(
            primary=primary,
            alternatives=alternatives,
            outcome=outcome,
            metadata={
                "primary_count": len(primary),
                "alternative_count": len(alternatives),
            },
        )

    def search_candidates_with_fallback_result(
        self,
        candidates: list[dict],
        query: str,
        max_results: int = 5,
        cancel_event: threading.Event | None = None,
        progress_callback: Callable[[], None] | None = None,
    ) -> SearchResult[dict]:
        """Typed counterpart to the legacy lyrics/direct fallback search."""
        fallback_kwargs = (
            {"progress_callback": progress_callback}
            if progress_callback is not None
            else {}
        )
        items = (
            self.search_candidates_with_fallback(
                candidates,
                query,
                max_results=max_results,
                cancel_event=cancel_event,
                **fallback_kwargs,
            )
            or []
        )
        primary = tuple(
            item for item in items if item.get("identity_status") == "confirmed"
        )
        alternatives = tuple(
            item
            for item in items
            if item.get("identity_status") in {"alternative", "uncertain"}
        )
        if primary:
            outcome = self._dependencies.typed_provider_outcome.ok(
                "lyrics-direct-fallback", primary
            )
        elif alternatives:
            outcome = self._dependencies.typed_provider_outcome.partial(
                "lyrics-direct-fallback",
                alternatives,
                error_type="NoConfidentPrimaryMatches",
            )
        else:
            outcome = self._dependencies.typed_provider_outcome.empty(
                "lyrics-direct-fallback"
            )
        return SearchResult(
            primary=primary,
            alternatives=alternatives,
            outcome=outcome,
            metadata={
                "primary_count": len(primary),
                "alternative_count": len(alternatives),
            },
        )
