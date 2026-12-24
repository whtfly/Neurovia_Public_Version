"""Deadline-aware execution helpers for concurrent music providers."""

from __future__ import annotations

import logging
import threading
import time
from concurrent.futures import FIRST_COMPLETED, CancelledError


logger = logging.getLogger("music.provider")


class ProviderExecution:
    """Track provider futures and wait within a shared, cancellable deadline."""

    def __init__(
        self,
        dependencies,
        total_search_deadline: float,
        cancel_event: threading.Event,
        external_cancel_event: threading.Event | None,
    ) -> None:
        self._dependencies = dependencies
        self._total_search_deadline = total_search_deadline
        self._cancel_event = cancel_event
        self._external_cancel_event = external_cancel_event
        self._completion_times = {}
        self._completion_events = {}
        self._completion_deadlines = {}

    def track_provider_future(
        self,
        future,
        *,
        deadline: float | None = None,
        provider: str = "unknown",
    ):
        """Record completion time and the deadline assigned to this provider wave."""
        completed = threading.Event()
        self._completion_events[future] = completed
        self._completion_deadlines[future] = (
            self._total_search_deadline if deadline is None else deadline
        )

        def mark_completed(done_future):
            """Record provider completion for deadline-aware result collection."""
            completed_at = time.monotonic()
            self._completion_times[done_future] = completed_at
            completed.set()
            completion_deadline = self._completion_deadlines[done_future]
            if completed_at > completion_deadline:
                logger.warning(
                    "[MUSIC][CANDIDATE][LATE_COMPLETION] provider=%s late_by_ms=%.1f",
                    provider,
                    (completed_at - completion_deadline) * 1000,
                )

        future.add_done_callback(mark_completed)
        return future

    def read_provider_future(self, future, provider):
        """Return a normalized outcome, preserving cancellation and late timeout."""
        self._completion_events[future].wait()
        if future.cancelled():
            return self._dependencies.provider_outcome(
                provider=provider,
                status=self._dependencies.provider_status.CANCELLED,
                error_type="ProviderFutureCancelled",
            )
        if self._completion_times[future] > self._completion_deadlines.get(
            future, self._total_search_deadline
        ):
            return self._dependencies.provider_outcome(
                provider=provider,
                status=self._dependencies.provider_status.TIMEOUT,
                error_type="ProviderTimeout",
                retryable=True,
            )
        try:
            value = future.result()
        except CancelledError:
            return self._dependencies.provider_outcome(
                provider=provider,
                status=self._dependencies.provider_status.CANCELLED,
                error_type="ProviderFutureCancelled",
            )
        return self._dependencies.coerce_provider_outcome(provider, value)

    def wait_for_primary_providers(
        self,
        futures,
        search_deadline: float,
        provider_search_grace: float,
    ) -> tuple[set, bool]:
        """Wait for both primary providers and cancel unfinished futures safely."""
        done, pending = self.wait_for_providers(
            futures,
            max(0.0, search_deadline - time.monotonic()),
            first_completed=True,
        )
        if self._cancel_event.is_set():
            for future in pending:
                future.cancel()
            return done, True

        if pending:
            remaining = max(0.0, search_deadline - time.monotonic())
            if remaining:
                late_done, pending = self.wait_for_providers(pending, remaining)
                done.update(late_done)
            if (
                pending
                and provider_search_grace > 0
                and not self._cancel_event.is_set()
            ):
                grace_done, pending = self.wait_for_providers(
                    pending,
                    provider_search_grace,
                )
                done.update(grace_done)

        if self._cancel_event.is_set():
            for future in pending:
                future.cancel()
            return done, True

        for future in pending:
            if future.done():
                # Close the race between wait() returning and timeout cleanup.
                done.add(future)
            else:
                future.cancel()

        return done, False

    def wait_for_providers(self, futures, timeout, *, first_completed=False):
        """Wait for provider futures, polling external cancellation when needed."""
        pending_futures = set(futures)
        if self._external_cancel_event is None:
            kwargs = {"timeout": timeout}
            if first_completed:
                kwargs["return_when"] = FIRST_COMPLETED
            return self._dependencies.wait(pending_futures, **kwargs)

        completed_futures = set()
        deadline = time.monotonic() + timeout
        while pending_futures:
            if self._cancel_event.is_set():
                break
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break
            kwargs = {"timeout": min(0.25, remaining)}
            if first_completed:
                kwargs["return_when"] = FIRST_COMPLETED
            completed, pending_futures = self._dependencies.wait(
                pending_futures, **kwargs
            )
            completed_futures.update(completed)
            if not completed or (first_completed and completed):
                break
        return completed_futures, pending_futures
