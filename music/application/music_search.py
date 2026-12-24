"""Primary audio search orchestration.

Provider and ranking capabilities are supplied through explicit dependencies.
"""

from __future__ import annotations

import logging
import threading
import time
from concurrent.futures import Future, wait
from dataclasses import dataclass
from typing import Any

from music.application.music_search_candidates import (
    _balance_primary_provider_results,
    prepare_primary_results,
)
from music.application.music_search_execution import ProviderExecution
from music.application.music_search_reporting import (
    log_search_summary,
    read_primary_provider,
)
from music.domain.results.provider_outcome import (
    ProviderOutcome,
    ProviderStatus as DomainProviderStatus,
)
from music.domain.results.search_result import SearchResult

logger = logging.getLogger("music.provider")


def _submit_primary_provider(
    dependencies, provider, search_method, query, max_results, cancel_event
):
    """Submit one primary provider without aborting the other provider on rejection."""
    try:
        future = dependencies.submit_with_context(
            dependencies.search_executor,
            dependencies.invoke_provider_outcome,
            provider,
            search_method,
            query,
            max_results,
            cancel_event=cancel_event,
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


class MusicSearch:
    """Coordinate concurrent provider searches and rank the resulting candidates."""

    def __init__(self, dependencies: MusicSearchDependencies) -> None:
        self._dependencies = dependencies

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
    ) -> list[dict] | SearchResult[dict] | None:
        """Ищет треки на двух площадках параллельно."""
        if (
            not isinstance(max_results, int)
            or isinstance(max_results, bool)
            or max_results < 1
        ):
            raise ValueError("max_results must be positive")
        cache_limit = max_results if cache_max_results is None else cache_max_results
        if (
            not isinstance(cache_limit, int)
            or isinstance(cache_limit, bool)
            or cache_limit < 1
        ):
            raise ValueError("cache_max_results must be positive")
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
        cache_factory = self._dependencies.get_music_cache
        cache = (
            cache_factory()
            if callable(cache_factory)
            else self._dependencies.music_cache
        )
        cache_query = (
            "v2|"
            + query
            + "|artist="
            + str((expected or {}).get("artist") or "")
            + "|title="
            + str((expected or {}).get("title") or "")
        )
        if cache is not None:
            get_search_outcome = getattr(cache, "get_search_outcome", None)
            try:
                cached_outcome = (
                    get_search_outcome(
                        "audio_raw:v3:combined",
                        cache_query,
                        cache_limit,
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
            cached_raw = cache.get_search(
                "audio_raw:v3:combined",
                cache_query,
                cache_limit,
            )
            if cached_raw is not None:
                cached_results = self._dependencies.rank_raw_candidates(
                    cached_raw,
                    query,
                    expected=expected,
                    max_results=max_results,
                    cancel_event=cancel_event,
                )
                if cancel_event is not None and cancel_event.is_set():
                    return None
                if allow_unverified and not cached_results:
                    cached_results = [
                        self._dependencies.normalise_provider_track_identity(item)
                        for item in cached_raw
                        if isinstance(item, dict)
                    ][:max_results]
                if cached_results:
                    cached_results = _balance_primary_provider_results(
                        cached_results,
                        max_results,
                    )
                    logger.info(
                        "[MUSIC][CACHE][RAW_HIT] results=%s",
                        len(cached_raw),
                    )
                    return (
                        SearchResult(
                            primary=tuple(cached_results),
                            outcome=ProviderOutcome.ok(
                                "audio", cached_results, metadata={"cache_hit": True}
                            ),
                            metadata={"cache_hit": True, "providers": ()},
                        )
                        if return_outcome
                        else cached_results
                    )
                logger.info("[MUSIC][CACHE][RAW_MISS] reason=no_relevant_candidates")

        external_cancel_event = cancel_event
        if cancel_event is None:
            cancel_event = threading.Event()
        logger.info("[MUSIC][SEARCH][START] query_len=%s", len(query))

        search_started_at = time.monotonic()
        provider_search_deadline = search_started_at + max(
            0.0,
            self._dependencies.provider_search_timeout,
        )
        total_search_deadline = provider_search_deadline + max(
            0.0,
            self._dependencies.provider_search_grace,
        )
        search_deadline = min(
            total_search_deadline,
            search_started_at + 7.0,
        )
        primary_completion_deadline = total_search_deadline
        execution = ProviderExecution(
            self._dependencies,
            total_search_deadline,
            cancel_event,
            external_cancel_event,
        )

        provider_started_at = {"SoundCloud": time.monotonic()}
        soundcloud_future = execution.track_provider_future(
            _submit_primary_provider(
                self._dependencies,
                "SoundCloud",
                self._dependencies.search_soundcloud,
                query,
                max_results,
                cancel_event,
            ),
            deadline=primary_completion_deadline,
            provider="SoundCloud",
        )

        provider_started_at["YouTube"] = time.monotonic()
        youtube_future = execution.track_provider_future(
            _submit_primary_provider(
                self._dependencies,
                "YouTube",
                self._dependencies.search_youtube,
                query,
                max_results,
                cancel_event,
            ),
            deadline=primary_completion_deadline,
            provider="YouTube",
        )

        provider_outcomes: list[Any] = []
        progress_notified = False

        def notify_adaptive_extension() -> None:
            """Publish one best-effort progress update before the slower wave."""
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

        # Both providers share one deadline. Waiting on Future.result()
        # sequentially could make the user wait indefinitely when a provider
        # stalls; unfinished work is cancelled where possible and ignored.
        # The primary wave has its own cutoff; the official-audio extension
        # uses the remaining shared budget up to total_search_deadline.
        done, pending = execution.wait_for_providers(
            (soundcloud_future, youtube_future),
            max(0.0, search_deadline - time.monotonic()),
        )
        if cancel_event.is_set():
            for future in pending:
                future.cancel()
            return None

        timed_out_sources = []
        soundcloud_results, soundcloud_outcome, soundcloud_timed_out = (
            read_primary_provider(
                soundcloud_future,
                "SoundCloud",
                completed=soundcloud_future in done,
                execution=execution,
                dependencies=self._dependencies,
                query=query,
            )
        )
        provider_outcomes.append(soundcloud_outcome)
        if soundcloud_timed_out:
            timed_out_sources.append("SoundCloud")

        youtube_results, youtube_outcome, youtube_timed_out = read_primary_provider(
            youtube_future,
            "YouTube",
            completed=youtube_future in done,
            execution=execution,
            dependencies=self._dependencies,
            query=query,
        )
        provider_outcomes.append(youtube_outcome)
        if youtube_timed_out:
            timed_out_sources.append("YouTube")

        # A provider that misses the fast wave gets the adaptive extension.
        # Do not cancel its original future: a slow SoundCloud response must
        # remain eligible while the second wave is open.
        early_extension_futures = {}
        if pending and time.monotonic() < provider_search_deadline:
            notify_adaptive_extension()
            extension_query = f"{query.strip()} official audio"
            pending_primary = {
                "SoundCloud": soundcloud_future,
                "YouTube": youtube_future,
            }
            for provider, method in (
                ("SoundCloud", self._dependencies.search_soundcloud),
                ("YouTube", self._dependencies.search_youtube),
            ):
                primary_future = pending_primary[provider]
                if primary_future not in pending:
                    continue
                future = _submit_primary_provider(
                    self._dependencies,
                    provider,
                    method,
                    extension_query,
                    max_results,
                    cancel_event,
                )
                early_extension_futures[provider] = execution.track_provider_future(
                    future,
                    deadline=total_search_deadline,
                    provider=provider,
                )

        if pending and (not soundcloud_results or not youtube_results):
            extended_done, pending = execution.wait_for_providers(
                (*pending, *early_extension_futures.values()),
                max(0.0, provider_search_deadline - time.monotonic()),
            )
            if cancel_event.is_set():
                for future in (
                    soundcloud_future,
                    youtube_future,
                    *early_extension_futures.values(),
                ):
                    future.cancel()
                return None
            done.update(extended_done)
            if pending and self._dependencies.provider_search_grace > 0:
                grace_done, pending = execution.wait_for_providers(
                    pending,
                    max(0.0, total_search_deadline - time.monotonic()),
                )
                done.update(grace_done)
            soundcloud_completed_future = (
                soundcloud_future
                if soundcloud_future in extended_done
                else early_extension_futures.get("SoundCloud")
            )
            if (
                soundcloud_completed_future is not None
                and soundcloud_completed_future in extended_done
            ):
                soundcloud_results, soundcloud_outcome, soundcloud_timed_out = (
                    read_primary_provider(
                        soundcloud_completed_future,
                        "SoundCloud",
                        completed=True,
                        execution=execution,
                        dependencies=self._dependencies,
                        query=query,
                    )
                )
                provider_outcomes[0] = soundcloud_outcome
                if soundcloud_timed_out and "SoundCloud" not in timed_out_sources:
                    timed_out_sources.append("SoundCloud")
                else:
                    timed_out_sources = [
                        source for source in timed_out_sources if source != "SoundCloud"
                    ]
            youtube_completed_future = (
                youtube_future
                if youtube_future in extended_done
                else early_extension_futures.get("YouTube")
            )
            if (
                youtube_completed_future is not None
                and youtube_completed_future in extended_done
            ):
                youtube_results, youtube_outcome, youtube_timed_out = (
                    read_primary_provider(
                        youtube_completed_future,
                        "YouTube",
                        completed=True,
                        execution=execution,
                        dependencies=self._dependencies,
                        query=query,
                    )
                )
                provider_outcomes[1] = youtube_outcome
                if youtube_timed_out and "YouTube" not in timed_out_sources:
                    timed_out_sources.append("YouTube")
                else:
                    timed_out_sources = [
                        source for source in timed_out_sources if source != "YouTube"
                    ]
        for future in pending:
            future.cancel()

        _results, raw_results, preliminary, final_results = prepare_primary_results(
            youtube_results,
            soundcloud_results,
            query,
            expected,
            max_results,
            self._dependencies,
            allow_unverified=allow_unverified,
        )

        if cancel_event.is_set():
            return None

        if not preliminary and raw_results and not cancel_event.is_set():
            preliminary_fallback = self._dependencies.rank_raw_candidates(
                raw_results,
                query,
                expected=expected,
                max_results=max_results,
                cancel_event=cancel_event,
            )
            if preliminary_fallback:
                final_results = preliminary_fallback

        if (
            not final_results
            and time.monotonic() < total_search_deadline
            and not cancel_event.is_set()
        ):
            notify_adaptive_extension()
            extension_query = f"{query.strip()} official audio"
            extension_futures = dict(early_extension_futures)
            for provider, method in (
                ("SoundCloud", self._dependencies.search_soundcloud),
                ("YouTube", self._dependencies.search_youtube),
            ):
                if provider in extension_futures:
                    continue
                provider_key = provider.casefold()
                has_ranked_provider_result = any(
                    provider_key in str(item.get("source") or "").casefold()
                    or (
                        provider == "SoundCloud"
                        and "soundcloud.com" in str(item.get("url") or "").casefold()
                    )
                    or (
                        provider == "YouTube"
                        and (
                            "youtube.com" in str(item.get("url") or "").casefold()
                            or "youtu.be/" in str(item.get("url") or "").casefold()
                        )
                    )
                    for item in (final_results or [])
                )
                if has_ranked_provider_result:
                    continue
                future = _submit_primary_provider(
                    self._dependencies,
                    provider,
                    method,
                    extension_query,
                    max_results,
                    cancel_event,
                )
                extension_futures[provider] = execution.track_provider_future(
                    future,
                    deadline=total_search_deadline,
                    provider=provider,
                )

            extension_done, extension_pending = execution.wait_for_providers(
                extension_futures.values(),
                max(0.0, total_search_deadline - time.monotonic()),
            )
            if cancel_event.is_set():
                for future in (soundcloud_future, youtube_future, *extension_futures.values()):
                    future.cancel()
                return None

            # A fast extension result must not discard the other provider's
            # response while the shared grace budget is still available.
            if extension_done and extension_pending:
                late_done, extension_pending = execution.wait_for_providers(
                    extension_pending,
                    max(0.0, total_search_deadline - time.monotonic()),
                )
                extension_done = set(extension_done) | set(late_done)
            for future in extension_pending:
                future.cancel()

            extension_results = {"SoundCloud": [], "YouTube": []}
            for provider, future in extension_futures.items():
                provider_results, provider_outcome, provider_timed_out = (
                    read_primary_provider(
                        future,
                        provider,
                        completed=future in extension_done,
                        execution=execution,
                        dependencies=self._dependencies,
                        query=extension_query,
                    )
                )
                extension_results[provider] = provider_results
                provider_outcomes.append(provider_outcome)
                if provider_timed_out:
                    timed_out_sources.append(provider)

            if any(extension_results.values()):
                youtube_results.extend(extension_results["YouTube"])
                soundcloud_results.extend(extension_results["SoundCloud"])
                _results, raw_results, preliminary, final_results = prepare_primary_results(
                    youtube_results,
                    soundcloud_results,
                    query,
                    expected,
                    max_results,
                    self._dependencies,
                    allow_unverified=allow_unverified,
                )

        if raw_results and not cancel_event.is_set():
            ranked_results = self._dependencies.rank_raw_candidates(
                raw_results,
                query,
                expected=expected,
                max_results=max_results,
                cancel_event=cancel_event,
            )
            if not ranked_results and allow_unverified:
                ranked_results = raw_results[:max_results]
            final_results = (
                _balance_primary_provider_results(ranked_results, max_results)
                if ranked_results
                else None
            )

        if cancel_event.is_set():
            return None

        has_provider_failure = _provider_outcomes_are_degraded(provider_outcomes)
        if has_provider_failure:
            logger.info(
                "[MUSIC][CACHE][WRITE_SKIPPED] reason=provider_degraded outcomes=%s",
                ",".join(
                    f"{outcome.provider}:{getattr(outcome.status, 'value', outcome.status)}"
                    for outcome in provider_outcomes
                ),
            )
        if raw_results and cache is not None and not has_provider_failure:
            cache.set_search(
                "audio_raw:v3:combined",
                cache_query,
                cache_limit,
                raw_results[:cache_limit],
            )
        elif (
            cache is not None
            and not raw_results
            and not final_results
            and not has_provider_failure
            and provider_outcomes
            and all(
                getattr(outcome.status, "value", outcome.status)
                in {"empty"}
                for outcome in provider_outcomes
            )
        ):
            set_negative_search = getattr(cache, "set_negative_search", None)
            if callable(set_negative_search):
                try:
                    set_negative_search(
                        "audio_raw:v3:combined",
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
