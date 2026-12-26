"""Concurrent provider search for lyrics-derived music candidates."""

from __future__ import annotations

import inspect
import logging
import threading
import time
from concurrent.futures import FIRST_COMPLETED, CancelledError, wait
from typing import Callable

from music.application.candidate_provider_finalizer import (
    finalize_candidate_metadata,
)
from music.application.candidate_provider_result_collector import (
    CandidateProviderCollectionState,
    CandidateProviderResultCollector,
)
from music.application.candidate_search_dependencies import (
    CandidateProviderSearchDependencies,
)
from music.domain.models.search_deadline import SearchDeadline

logger = logging.getLogger("music.provider")


class CandidateProviderSearch:
    """Search audio providers and validate results against lyric candidates."""

    def __init__(self, dependencies: CandidateProviderSearchDependencies) -> None:
        self._dependencies = dependencies

    def search_candidates(
        self,
        candidates: list[dict],
        max_results: int = 5,
        cancel_event: threading.Event | None = None,
        progress_callback: Callable[[], None] | None = None,
    ) -> list[dict] | None:
        """Search providers concurrently and collect verified matches through a shared deadline."""
        if (
            not isinstance(max_results, int)
            or isinstance(max_results, bool)
            or max_results < 1
        ):
            raise ValueError("max_results must be positive")
        if cancel_event is not None and cancel_event.is_set():
            return None
        external_cancel_event = cancel_event
        if cancel_event is None:
            cancel_event = threading.Event()

        usable = []
        cleaned_queries = []
        for candidate in candidates:
            if not isinstance(candidate, dict) or not candidate.get("title"):
                continue
            clean_artist = self._dependencies.clean_provider_query_part(
                str(candidate.get("artist") or "")
            )
            clean_title = self._dependencies.clean_provider_query_part(
                str(candidate["title"])
            )
            if not clean_title:
                continue
            usable.append(candidate)
            cleaned_queries.append((clean_artist, clean_title))
            if len(usable) >= 5:
                break
        if not usable:
            logger.info("[MUSIC][CANDIDATES][NO_RESULTS] no usable lyric candidates")
            return None
        logger.info(
            "[MUSIC][CANDIDATES][SEARCH_START] candidates=%s "
            "max_results=%s primary_budget=8.0 extension_budget=9.0 "
            "max_audio_stage_seconds=17.0",
            len(usable),
            max_results,
        )

        search_started_at = time.monotonic()
        primary_deadline = search_started_at + 8.0
        extension_deadline = primary_deadline + 9.0
        deadline = primary_deadline

        futures = {}
        provider_cancel_events: dict[object, threading.Event] = {}
        future_deadlines: dict[object, float] = {}
        completion_lock = threading.Lock()
        completion_times: dict[object, float] = {}
        completion_events: dict[object, threading.Event] = {}
        dropped_by_reason: dict[str, int] = {}
        rejected_provider_attempts: set[tuple[int, str]] = set()
        resolved_metadata_by_url: dict[str, dict | None] = {}

        def completed_before_deadline(future) -> bool:
            """Accept only provider futures that became terminal within their wave."""
            if not future.done():
                return False
            completion_events[future].wait()
            with completion_lock:
                completed_at = completion_times.get(future)
            return completed_at is not None and completed_at <= future_deadlines[future]

        def submit_provider(
            index: int,
            song: dict,
            source: str,
            query: str,
            completion_deadline: float,
        ) -> bool:
            """Submit one candidate/provider pair without blocking other sources."""
            attempt_key = (index, source)
            if cancel_event.is_set() or attempt_key in rejected_provider_attempts:
                return False
            method = (
                self._dependencies.search_youtube
                if source == "YouTube"
                else self._dependencies.search_soundcloud
            )
            provider_cancel_event = threading.Event()
            provider_kwargs = {"cancel_event": provider_cancel_event}
            try:
                parameters = inspect.signature(method).parameters
            except (TypeError, ValueError):
                parameters = {}
            try:
                submit_parameters = inspect.signature(
                    self._dependencies.submit_candidate_provider
                ).parameters
            except (TypeError, ValueError):
                submit_parameters = {}
            submit_accepts_kwargs = any(
                parameter.kind is inspect.Parameter.VAR_KEYWORD
                for parameter in submit_parameters.values()
            )
            if (
                ("deadline" in parameters or any(
                    parameter.kind is inspect.Parameter.VAR_KEYWORD
                    for parameter in parameters.values()
                ))
                and (
                    "deadline" in submit_parameters or submit_accepts_kwargs
                )
            ):
                provider_kwargs["deadline"] = SearchDeadline(completion_deadline)
            try:
                future = self._dependencies.submit_candidate_provider(
                    self._dependencies.invoke_provider_outcome,
                    source,
                    method,
                    query,
                    max_results + 1,
                    **provider_kwargs,
                )
            except Exception as exc:
                rejected_provider_attempts.add(attempt_key)
                reason = f"provider_submit_rejected_{source.casefold()}"
                first_rejection = reason not in dropped_by_reason
                dropped_by_reason[reason] = dropped_by_reason.get(reason, 0) + 1
                if first_rejection:
                    logger.warning(
                        "[MUSIC][CANDIDATE][SUBMIT_ERROR] provider=%s error_type=%s",
                        source,
                        type(exc).__name__,
                        exc_info=True,
                    )
                return False
            if future is None:
                rejected_provider_attempts.add(attempt_key)
                reason = f"provider_submit_rejected_{source.casefold()}"
                first_rejection = reason not in dropped_by_reason
                dropped_by_reason[reason] = dropped_by_reason.get(reason, 0) + 1
                if first_rejection:
                    logger.warning(
                        "[MUSIC][CANDIDATE][SUBMIT_REJECTED] provider=%s "
                        "dropped_reason=provider_submit_rejected",
                        source,
                    )
                return False
            provider_cancel_events[future] = provider_cancel_event
            completion_event = threading.Event()
            completion_events[future] = completion_event
            submitted_at = time.monotonic()
            future_deadlines[future] = completion_deadline

            def mark_completed(completed_future) -> None:
                completed_at = time.monotonic()
                with completion_lock:
                    completion_times[completed_future] = completed_at
                completion_event.set()
                if completed_at <= completion_deadline:
                    return
                try:
                    outcome = completed_future.result()
                except CancelledError:
                    outcome_status = "cancelled"
                except Exception:
                    outcome_status = "error"
                else:
                    if isinstance(outcome, self._dependencies.provider_outcome):
                        outcome_status = str(
                            getattr(outcome.status, "value", outcome.status)
                        )
                    elif isinstance(outcome, (list, tuple)):
                        outcome_status = "legacy_success" if outcome else "legacy_empty"
                    else:
                        outcome_status = "malformed_payload"
                logger.warning(
                    "[MUSIC][CANDIDATE][LATE_COMPLETION] provider=%s outcome=%s "
                    "elapsed_ms=%.1f deadline_ms=%.1f",
                    source,
                    outcome_status,
                    (completed_at - submitted_at) * 1000,
                    (completion_deadline - submitted_at) * 1000,
                )

            future.add_done_callback(mark_completed)
            futures[future] = (index, song, source, submitted_at)
            return True

        def cancel_provider_future(future) -> None:
            """Signal cooperative cancellation before attempting Future cancellation."""
            provider_cancel_event = provider_cancel_events.get(future)
            if provider_cancel_event is not None:
                provider_cancel_event.set()
            future.cancel()

        # Genius candidates arrive in relevance order; start only the first wave.
        for index, song in enumerate(usable[:3]):
            clean_artist, clean_title = cleaned_queries[index]
            query = f"{clean_artist} {clean_title}".strip()
            for source in ("SoundCloud", "YouTube"):
                # Provider admission is independent: a full slot for one source
                # must not prevent the other source from starting.
                submit_provider(index, song, source, query, primary_deadline)
        pending = set(futures)
        grouped: list[list[dict]] = [[] for _ in usable]
        timed_out = []
        processed = set()
        collection_state = CandidateProviderCollectionState(
            cleaned_queries=cleaned_queries,
            grouped=grouped,
            processed=processed,
            resolved_metadata_by_url=resolved_metadata_by_url,
            dropped_by_reason=dropped_by_reason,
        )
        result_collector = CandidateProviderResultCollector(
            self._dependencies,
            collection_state,
            cancel_event,
        )

        def has_enough_confirmed_results(items: list[dict]) -> bool:
            """Stop waiting once any provider has supplied a verified result."""
            for item in items:
                if (
                    item.get("identity_status") != "confirmed"
                    or item.get("is_flat")
                    or item.get("artist_verified") is not True
                ):
                    continue
                matched_artist, _separator, matched_title = str(
                    item.get("matched_song") or ""
                ).partition(" — ")
                clean_artist = self._dependencies.clean_provider_query_part(
                    matched_artist
                )
                clean_title = self._dependencies.clean_provider_query_part(
                    matched_title
                )
                try:
                    allowed = self._dependencies.filter_unwanted_variants(
                        [item],
                        f"{clean_artist} {clean_title}".strip(),
                    )
                except Exception:
                    return False
                if allowed:
                    return True
            return False

        def wait_with_cancellation(futures_to_wait, timeout, *, first_completed=False):
            """Wait for a provider wave while polling external cancellation."""
            pending_futures = set(futures_to_wait)
            completed_futures = set()
            if external_cancel_event is None:
                kwargs = {"timeout": timeout}
                if first_completed:
                    kwargs["return_when"] = FIRST_COMPLETED
                return (self._dependencies.wait or wait)(pending_futures, **kwargs)

            wait_deadline = time.monotonic() + timeout
            while pending_futures:
                if cancel_event.is_set():
                    break
                remaining = wait_deadline - time.monotonic()
                if remaining <= 0:
                    break
                kwargs = {"timeout": min(0.25, remaining)}
                if first_completed:
                    kwargs["return_when"] = FIRST_COMPLETED
                completed, pending_futures = (self._dependencies.wait or wait)(
                    pending_futures, **kwargs
                )
                completed_futures.update(completed)
                if first_completed and completed:
                    break
            return completed_futures, pending_futures

        # Wait for both providers through the shared primary deadline. A
        # complete first page from one source must not suppress better matches
        # or alternatives that the other source may still return.
        done, pending = wait_with_cancellation(
            pending,
            max(0.0, primary_deadline - time.monotonic()),
            first_completed=True,
        )
        if cancel_event is not None and cancel_event.is_set():
            for future in pending:
                cancel_provider_future(future)
            return None
        done = {future for future in done if completed_before_deadline(future)}
        pending.update(future for future in futures if future not in done)
        result_collector.collect(done, futures)
        combined = result_collector.combine(max_results)

        enough_confirmed_results = has_enough_confirmed_results(combined)
        while pending and not enough_confirmed_results:
            remaining = max(0.0, primary_deadline - time.monotonic())
            if remaining <= 0:
                break
            late_done, pending = wait_with_cancellation(
                pending,
                remaining,
                first_completed=True,
            )
            if cancel_event is not None and cancel_event.is_set():
                for future in pending:
                    cancel_provider_future(future)
                return None
            on_time_late_done = {
                future for future in late_done if completed_before_deadline(future)
            }
            pending.update(late_done - on_time_late_done)
            result_collector.collect(on_time_late_done, futures)
            combined = result_collector.combine(max_results)
            enough_confirmed_results = has_enough_confirmed_results(combined)
            if not late_done:
                break

        # Start the second budget when wave one actually finishes. A provider
        # that consumes all eight seconds therefore gets exactly nine more.
        extension_needed = not enough_confirmed_results
        if extension_needed:
            # The first-wave deadline is a hard boundary. Do not keep stale
            # provider work alive while the official-audio wave is running.
            for future in tuple(pending):
                _, _, source, _submitted_at = futures[future]
                if source not in timed_out:
                    timed_out.append(source)
                    logger.warning(
                        "[MUSIC][CANDIDATE][TIMEOUT] provider=%s wave=primary",
                        source,
                    )
                cancel_provider_future(future)
            pending.clear()
            extension_deadline = min(
                search_started_at + 17.0,
                time.monotonic() + 9.0,
            )
            deadline = extension_deadline

        combined = result_collector.combine(max_results)

        # If the first pass is underfilled, use the remaining extension window.
        if not extension_needed:
            for future in pending:
                cancel_provider_future(future)
        if (
            extension_needed
            and progress_callback is not None
            and not cancel_event.is_set()
            and time.monotonic() < extension_deadline
        ):
            try:
                progress_callback()
            except Exception:
                logger.debug(
                    "[MUSIC][CANDIDATES][EXTENSION_NOTICE_FAILED]",
                    exc_info=True,
                )

        # Admit candidates four and five during the extension window.
        if (
            extension_needed
            and not cancel_event.is_set()
            and time.monotonic() < extension_deadline
        ):
            available_sources = {
                str(item.get("source") or "").casefold()
                for item in combined
                if item.get("identity_status") == "confirmed"
                and not item.get("is_flat")
                and item.get("artist_verified") is True
            }
            missing_sources = {
                source
                for source in ("soundcloud", "youtube")
                if not any(source in available for available in available_sources)
            }
            wave_two = set()
            # Retry a primary candidate with the official-audio query only
            # when that candidate/provider produced no provisional track.
            # A flat result is still evidence that the provider answered; its
            # metadata is resolved by the bounded finalizer instead of issuing
            # a duplicate provider request.
            wave_two_submissions = 0
            for index in range(min(3, len(usable))):
                clean_artist, clean_title = cleaned_queries[index]
                query = f"{clean_artist} {clean_title} official audio".strip()
                # Flat responses are answered attempts. The finalizer resolves
                # their metadata; do not duplicate them in the official-audio wave.
                for source in ("YouTube", "SoundCloud"):
                    if (
                        time.monotonic() >= extension_deadline
                        or wave_two_submissions >= 8
                    ):
                        break
                    if (index, source) in rejected_provider_attempts:
                        continue
                    if any(
                        str(track.get("source") or "").casefold()
                        == source.casefold()
                        and track.get("is_flat") is True
                        for track in grouped[index]
                    ):
                        continue
                    if submit_provider(
                        index,
                        usable[index],
                        source,
                        query,
                        extension_deadline,
                    ):
                        wave_two.add(next(reversed(futures)))
                        wave_two_submissions += 1

            # Also admit Genius candidates four and five during the extension
            # window, without re-querying providers already represented above.
            for index in range(3, min(5, len(usable))):
                clean_artist, clean_title = cleaned_queries[index]
                query = f"{clean_artist} {clean_title} official audio".strip()
                for source in ("YouTube", "SoundCloud"):
                    if source.casefold() not in missing_sources:
                        continue
                    if (
                        time.monotonic() >= extension_deadline
                        or wave_two_submissions >= 8
                    ):
                        break
                    if (index, source) in rejected_provider_attempts:
                        continue
                    if any(
                        str(track.get("source") or "").casefold() == source.casefold()
                        for track in grouped[index]
                    ):
                        continue
                    if submit_provider(
                        index,
                        usable[index],
                        source,
                        query,
                        extension_deadline,
                    ):
                        wave_two.add(next(reversed(futures)))
                        wave_two_submissions += 1
            if wave_two or pending:
                wave_done, wave_pending = wait_with_cancellation(
                    pending | wave_two,
                    max(0.0, extension_deadline - time.monotonic()),
                )
                if cancel_event.is_set():
                    for future in wave_pending:
                        cancel_provider_future(future)
                    return None
                on_time_wave_done = {
                    future for future in wave_done if completed_before_deadline(future)
                }
                result_collector.collect(on_time_wave_done, futures)
                combined = result_collector.combine(max_results)
                pending = wave_pending

        if time.monotonic() >= deadline:
            unprocessed = set(futures) - processed
            completed_at_deadline = {
                future for future in unprocessed if completed_before_deadline(future)
            }
            result_collector.collect(completed_at_deadline, futures)
            for future in set(futures) - processed:
                _, _, source, _submitted_at = futures[future]
                if source not in timed_out:
                    timed_out.append(source)
                cancel_provider_future(future)
            for source in timed_out:
                logger.warning(
                    "[MUSIC][CANDIDATE][TIMEOUT] provider=%s",
                    source,
                )
                logger.warning(
                    "[MUSIC][CANDIDATES][TIMEOUT] provider=%s",
                    source,
                )

        if cancel_event.is_set():
            return None

        combined = result_collector.combine(max_results)
        healthy_sources = {
            source.casefold() for source in result_collector.healthy_sources
        }
        failed_sources = {
            source
            for source in result_collector.failed_sources
            if source.casefold() not in healthy_sources
        }
        failed_sources.update(source for source in timed_out)
        record_failure = getattr(self._dependencies, "record_provider_failure", None)
        cooldown_exempt_sources = {
            source.casefold() for source in result_collector.cooldown_exempt_sources
        }
        if callable(record_failure):
            for source in failed_sources:
                if source.casefold() not in cooldown_exempt_sources:
                    record_failure(source, operation="search")

        if combined:
            combined = finalize_candidate_metadata(
                self._dependencies,
                combined=combined,
                grouped=grouped,
                cleaned_queries=cleaned_queries,
                resolved_metadata_by_url=resolved_metadata_by_url,
                cancel_event=cancel_event,
                max_results=max_results,
                result_collector=result_collector,
                dropped_by_reason=dropped_by_reason,
                deadline=deadline,
            )
            if cancel_event.is_set():
                return None
            has_provider_failure = bool(failed_sources) or any(
                reason.startswith(
                    ("provider_partial", "provider_submit_rejected_")
                )
                for reason in dropped_by_reason
            )
            if combined:
                logger.info(
                    "[MUSIC][CANDIDATES][%s] received=%s usable_candidates=%s audio_candidates_received=%s results=%s timed_out=%s partial_degraded=%s dropped_by_reason=%s",
                    "PARTIAL" if has_provider_failure else "SUCCESS",
                    len(candidates),
                    len(usable),
                    result_collector.state.received_audio_candidates,
                    len(combined),
                    ",".join(timed_out) or "none",
                    has_provider_failure,
                    dropped_by_reason,
                )
                # The legacy list API is the ordinary selectable list. Ambiguous
                # and mismatched candidates are diagnostic-only, never peers of
                # confirmed tracks; if none are confirmed, return an empty result.
                return combined[:max_results]

        has_non_cancelled_provider_failure = bool(failed_sources)
        has_provider_cancelled = any(
            reason.startswith("provider_cancelled") for reason in dropped_by_reason
        )
        has_rate_limit = any(
            reason.startswith("provider_rate_limited") for reason in dropped_by_reason
        ) and has_non_cancelled_provider_failure
        has_provider_timeout = bool(timed_out)
        final_outcome = (
            "TIMEOUT"
            if timed_out or has_provider_timeout
            else "RATE_LIMITED"
            if has_rate_limit
            else "ERROR"
            if has_non_cancelled_provider_failure
            else "CANCELLED"
            if has_provider_cancelled
            else "FILTERED"
            if result_collector.state.received_audio_candidates
            else "NO_RESULTS"
        )
        logger.warning(
            "[MUSIC][CANDIDATES][%s] received=%s usable_candidates=%s audio_candidates_received=%s timed_out=%s dropped_by_reason=%s",
            final_outcome,
            len(candidates),
            len(usable),
            result_collector.state.received_audio_candidates,
            ",".join(timed_out) or "none",
            dropped_by_reason,
        )
        return None
