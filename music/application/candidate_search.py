"""Lyrics candidate search orchestration and typed result adaptation."""

from __future__ import annotations

import inspect
import logging
import math
import threading
import time
from concurrent.futures import FIRST_COMPLETED, wait
from typing import Callable

from music.application.candidate_provider_search import CandidateProviderSearch
from music.application.candidate_search_dependencies import CandidateSearchDependencies
from music.domain.models.search_deadline import SearchDeadline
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
        deadline: SearchDeadline | None = None,
    ) -> list[dict] | None:
        """Run verified lyric search and direct lyric discovery within one budget.

        Unverified LLM hypotheses are checked only after direct lyric discovery
        has completed without results, so both branches never compete for provider
        semaphore slots.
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
        exact_direct_track = any(
            isinstance(candidate, dict)
            and candidate.get("_direct_track") is True
            for candidate in candidates
        )
        identity_resolver = self._dependencies.track_identity_resolver
        if identity_resolver is not None:
            try:
                candidates = identity_resolver.resolve_candidates(
                    query,
                    candidates,
                    deadline=(
                        deadline.child(5.0)
                        if deadline is not None
                        else self._dependencies.search_deadline.after(5.0)
                    ),
                )
            except Exception as exc:
                # Identity enrichment is optional: provider failure must not prevent
                # the existing lyric/audio discovery path from running.
                logger.warning(
                    "[MUSIC][IDENTITY][RESOLVER_FAILED] error=%s",
                    type(exc).__name__,
                    exc_info=True,
                )
        verified_candidates = (
            candidates
            if all(
                isinstance(candidate, dict)
                and self._is_verified_lyric_candidate(candidate)
                for candidate in candidates
            )
            else [
                candidate
                for candidate in candidates
                if self._is_verified_lyric_candidate(candidate)
            ]
        )
        unverified_llm_candidates = [
            candidate for candidate in candidates
            if isinstance(candidate, dict)
            and candidate.get("_llm_resolved") is True
            and not self._is_verified_lyric_candidate(candidate)
        ]
        # Only speculative LLM hypotheses must wait until direct discovery has
        # completed. An ordinary/empty candidate set still runs both independent
        # branches concurrently so a fast direct result cannot cancel lyric lookup.
        sequential_unverified_fallback = (
            not verified_candidates and bool(unverified_llm_candidates)
        )

        operation_cancel = threading.Event()
        progress_lock = threading.Lock()
        progress_sent = False

        def notify_progress_once() -> None:
            """Publish one adaptive-search notice across both parallel branches."""
            nonlocal progress_sent
            if not callable(progress_callback):
                return
            with progress_lock:
                if progress_sent:
                    return
                progress_sent = True
            try:
                progress_callback()
            except Exception:
                logger.debug(
                    "[MUSIC][AUDIO][PROGRESS_NOTICE_FAILED]",
                    exc_info=True,
                )

        branch_progress_callback = (
            notify_progress_once if callable(progress_callback) else None
        )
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
        # One shared deadline covers direct discovery and any sequential
        # speculative-candidate retry.
        deadline = deadline or self._dependencies.search_deadline.after(17.0)

        def submit_candidate_branch(search_candidates: list[dict]) -> None:
            candidate_search = (
                self._dependencies.search_lyrics_candidates or self.search_candidates
            )
            candidate_kwargs = (
                {"progress_callback": branch_progress_callback}
                if branch_progress_callback is not None
                else {}
            )
            try:
                candidate_parameters = inspect.signature(candidate_search).parameters
            except (TypeError, ValueError):
                candidate_parameters = {}
            deadline_parameter = candidate_parameters.get("deadline")
            if (
                deadline_parameter is not None
                and deadline_parameter.kind is not inspect.Parameter.POSITIONAL_ONLY
            ):
                candidate_kwargs["deadline"] = deadline
            candidate_future = self._dependencies.submit_with_context(
                self._dependencies.search_executor,
                candidate_search,
                search_candidates,
                max_results,
                operation_cancel,
                **candidate_kwargs,
            )
            futures[track_completion(candidate_future)] = "lyrics_candidates"

        def submit_direct_branch():
            direct_kwargs = {}
            typed_direct_search = getattr(
                self._dependencies,
                "search_with_discovery_result",
                None,
            )
            direct_search = (
                typed_direct_search
                if callable(typed_direct_search)
                else self._dependencies.search_with_discovery
            )
            try:
                direct_parameters = inspect.signature(direct_search).parameters
            except (TypeError, ValueError):
                direct_parameters = {}
            accepts_direct_kwargs = any(
                parameter.kind is inspect.Parameter.VAR_KEYWORD
                for parameter in direct_parameters.values()
            )
            lyric_query_parameter = direct_parameters.get("lyric_query")
            if (
                not exact_direct_track
                and (
                    (
                        lyric_query_parameter is not None
                        and lyric_query_parameter.kind is not inspect.Parameter.POSITIONAL_ONLY
                    )
                    or accepts_direct_kwargs
                )
            ):
                direct_kwargs["lyric_query"] = True
            if branch_progress_callback is not None and (
                "progress_callback" in direct_parameters or accepts_direct_kwargs
            ):
                direct_kwargs["progress_callback"] = branch_progress_callback
            deadline_parameter = direct_parameters.get("deadline")
            if (
                deadline_parameter is not None
                and deadline_parameter.kind is not inspect.Parameter.POSITIONAL_ONLY
            ):
                direct_kwargs["deadline"] = deadline
            direct_future = self._dependencies.submit_with_context(
                self._dependencies.search_executor,
                direct_search,
                query,
                max_results,
                operation_cancel,
                **direct_kwargs,
            )
            futures[track_completion(direct_future)] = "original_query"
            return direct_future

        direct_fallback_needed = self._needs_direct_query_fallback(
            verified_candidates
        )
        logger.info(
            "[MUSIC][AUDIO][CASCADE_START] lyric_candidates=%s "
            "direct_fallback=%s timeout_seconds=17.0",
            len(verified_candidates),
            direct_fallback_needed,
        )

        if sequential_unverified_fallback:
            try:
                direct_future = submit_direct_branch()
                while not direct_future.done() and not deadline.expired():
                    if cancel_event is not None and cancel_event.is_set():
                        operation_cancel.set()
                        break
                    wait(
                        {direct_future},
                        timeout=min(0.2, deadline.remaining_seconds()),
                        return_when=FIRST_COMPLETED,
                    )
                if cancel_event is not None and cancel_event.is_set():
                    operation_cancel.set()
                else:
                    direct_value = (
                        direct_future.result() if direct_future.done() else None
                    )
                    direct_items = (
                        direct_value.items
                        if isinstance(direct_value, SearchResult)
                        else direct_value
                    )
                    direct_has_results = isinstance(
                        direct_items, (list, tuple)
                    ) and any(isinstance(item, dict) for item in direct_items)
                    direct_outcome = (
                        direct_value.outcome
                        if isinstance(direct_value, SearchResult)
                        else None
                    )
                    direct_status = (
                        str(getattr(direct_outcome.status, "value", direct_outcome.status)).casefold()
                        if direct_outcome is not None
                        else None
                    )
                    direct_empty_is_confirmed = (
                        not direct_has_results
                        and (
                            direct_status == "empty"
                            or direct_status is None
                        )
                    )
                    if direct_status in {"error", "timeout", "rate_limited", "cancelled"}:
                        degraded_paths.append("original_query")
                        if direct_status == "timeout":
                            timed_out_paths.append("original_query")
                    if (
                        direct_empty_is_confirmed
                        and not direct_has_results
                        and unverified_llm_candidates
                        and not operation_cancel.is_set()
                        and deadline.remaining_seconds() >= 4.0
                    ):
                        try:
                            submit_candidate_branch(unverified_llm_candidates)
                        except Exception as exc:
                            degraded_paths.append("lyrics_candidates")
                            logger.warning(
                                "[MUSIC][AUDIO][FALLBACK_SUBMIT_FAILED] "
                                "path=lyrics_candidates error=%s",
                                type(exc).__name__,
                            )
            except Exception as exc:
                degraded_paths.append("original_query")
                logger.warning(
                    "[MUSIC][AUDIO][FALLBACK_ERROR] path=original_query error=%s",
                    type(exc).__name__,
                    exc_info=True,
                )
        else:
            try:
                submit_candidate_branch(
                    verified_candidates
                    if verified_candidates
                    else [
                        candidate
                        for candidate in candidates
                        if isinstance(candidate, dict)
                        and candidate not in unverified_llm_candidates
                    ]
                )
            except Exception as exc:
                degraded_paths.append("lyrics_candidates")
                logger.warning(
                    "[MUSIC][AUDIO][FALLBACK_SUBMIT_FAILED] path=lyrics_candidates error=%s",
                    type(exc).__name__,
                )
            if direct_fallback_needed:
                try:
                    submit_direct_branch()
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
                    len(verified_candidates),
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
            # The cascade deadline is the outer cancellation boundary.
            # Do not add a second wait that could admit a late branch result.
            logger.warning(
                "[MUSIC][AUDIO][CASCADE_DEADLINE] pending_paths=%s duration_ms=%.1f",
                ",".join(futures[future] for future in pending) or "none",
                (time.monotonic() - search_started_at) * 1000,
            )
            # The shared deadline is a hard boundary. Do not wait again
            # after it has expired: a late branch must not be accepted or
            # cause a second wait against an already-terminal Future.
            if cancel_event is not None and cancel_event.is_set():
                operation_cancel.set()
                for future in pending:
                    future.cancel()
                return None
            operation_cancel.set()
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
            if completed_at is None or not future.done() or future.cancelled():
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
                if completed_at > deadline.expires_at:
                    late_partial = (
                        label == "lyrics_candidates"
                        and isinstance(branch_results, SearchResult)
                        and bool(branch_results.items)
                        and branch_results.outcome is not None
                        and str(
                            getattr(
                                branch_results.outcome.status,
                                "value",
                                branch_results.outcome.status,
                            )
                        ).casefold() == "partial"
                    )
                    if not late_partial:
                        degraded_paths.append(label)
                        timed_out_paths.append(label)
                        logger.warning(
                            "[MUSIC][AUDIO][FALLBACK_LATE_RESULT] path=%s "
                            "late_by_ms=%.1f",
                            label,
                            (completed_at - deadline.expires_at) * 1000,
                        )
                        # Only preserve a typed partial from the lyrics branch:
                        # its inner provider cascade has already bounded the work
                        # and explicitly marks the retained candidates as partial.
                        continue
                    degraded_paths.append(label)
                    timed_out_paths.append(label)
                    logger.info(
                        "[MUSIC][AUDIO][FALLBACK_LATE_PARTIAL] path=%s items=%s",
                        label,
                        len(branch_results.items),
                    )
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
            if item.get("uploader_artist_match") is True:
                score += 0.06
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
            if (
                not sequential_unverified_fallback
                and item.get("identity_status") == "uncertain"
            ):
                confirmed = self._dependencies.confirm_uncertain_direct_result(
                    item, verified_candidates
                )
                if confirmed:
                    identity_confirmed += 1
                    # Confirmation is an explicit identity decision. Promote the
                    # candidate before the eligibility pass below; otherwise the
                    # same candidate remains "uncertain" and is silently discarded.
                    item["identity_status"] = "confirmed"
                    item["identity_reason"] = "confirmed_against_lyrics_candidates"
                    if not item.get("match_confidence"):
                        item["match_confidence"] = "high"
                else:
                    identity_rejected += 1
        if direct_results:
            logger.info(
                "[MUSIC][AUDIO][IDENTITY_SUMMARY] direct=%s confirmed=%s rejected=%s",
                len(direct_results),
                identity_confirmed,
                identity_rejected,
            )

        # In the no-verified-evidence path, direct lyric consensus is the
        # identity source and may explicitly return uncertain alternatives.
        ranked_direct = sorted(
            (
                item
                for item in direct_results
                if item.get("identity_status") == "confirmed"
                or (
                    sequential_unverified_fallback
                    and item.get("identity_status") in {"uncertain", "alternative"}
                )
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
        seen_identities: set[tuple[str, str, int | None, str, str]] = set()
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
            source_key = self._dependencies.normalize_match_text(
                item.get("source") or item.get("provider") or ""
            )
            identity_key = (
                artist_key,
                title_key,
                duration_bucket,
                version_type,
                source_key,
            )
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
    def _is_verified_lyric_candidate(candidate: dict) -> bool:
        """Return whether a lyric candidate has evidence beyond an LLM hypothesis."""
        return isinstance(candidate, dict) and (
            not candidate.get("_llm_resolved")
            or candidate.get("_lrclib_verified") is True
            or candidate.get("_catalog_confirmed") is True
        )

    @staticmethod
    def _needs_direct_query_fallback(candidates: list[dict]) -> bool:
        """Require explicit LRCLib or catalog verification to skip raw-lyric search."""
        if not candidates:
            return True

        strong_lyrics_resolution = all(
            isinstance(candidate, dict)
            and (
                candidate.get("_lrclib_verified") is True
                or candidate.get("_catalog_confirmed") is True
            )
            for candidate in candidates
        )
        return not strong_lyrics_resolution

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
