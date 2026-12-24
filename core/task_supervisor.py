"""Tracks background futures and coordinates their bounded shutdown."""

from __future__ import annotations

import logging
import math
import threading
import time
from concurrent.futures import Future, wait
from typing import TypeVar

logger = logging.getLogger(__name__)
T = TypeVar("T")


class TaskSupervisor:
    """Owns submitted Future lifetimes across services without owning their executors.

    Executors retain their existing worker limits and provider-specific admission
    controls. The supervisor tracks submitted work, rejects new top-level submissions
    during shutdown, and allows already-running tasks to submit nested work while a
    graceful drain is in progress. Emergency shutdown disables that exception.
    """

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._futures: set[Future] = set()
        self._accepting = True
        self._allow_nested_submissions = False
        self._active_worker_threads: set[int] = set()
        self._shutdown_deadline: float | None = None

    def submit(self, executor, function, *args, **kwargs) -> Future[T]:
        """Submit and register work atomically against the shutdown admission gate."""
        worker_thread_id = threading.get_ident()
        with self._lock:
            nested_submission = (
                worker_thread_id in self._active_worker_threads
                and self._allow_nested_submissions
            )
            if not self._accepting and not nested_submission:
                future: Future[T] = Future()
                future.cancel()
                return future

            def run_supervised():
                """Mark the worker so an active task may finish its nested work."""
                current_thread_id = threading.get_ident()
                with self._lock:
                    self._active_worker_threads.add(current_thread_id)
                try:
                    return function(*args, **kwargs)
                finally:
                    with self._lock:
                        self._active_worker_threads.discard(current_thread_id)

            future = executor.submit(run_supervised)
            self._futures.add(future)

        future.add_done_callback(self._discard)
        return future

    def track(self, future: Future[T]) -> Future[T]:
        """Register a future and remove it atomically when it completes."""
        with self._lock:
            self._futures.add(future)
            accepting = self._accepting
            nested_submission = (
                threading.get_ident() in self._active_worker_threads
                and self._allow_nested_submissions
            )

        future.add_done_callback(self._discard)
        if not accepting and not nested_submission:
            # A running Future cannot be force-stopped; cancellation only removes
            # work that has not started, while wait_for_shutdown observes the rest.
            future.cancel()
        return future

    def _discard(self, future: Future) -> None:
        with self._lock:
            self._futures.discard(future)

    def begin_shutdown(self, timeout: float) -> None:
        """Stop admission and establish one monotonic deadline for all waiters."""
        if isinstance(timeout, bool) or not isinstance(timeout, (int, float)):
            raise ValueError("timeout must be finite and non-negative")
        try:
            normalized_timeout = float(timeout)
        except (OverflowError, ValueError) as exc:
            raise ValueError("timeout must be finite and non-negative") from exc
        if (
            not math.isfinite(normalized_timeout)
            or normalized_timeout < 0
            or normalized_timeout > threading.TIMEOUT_MAX
        ):
            raise ValueError("timeout must be finite and non-negative")
        with self._lock:
            if self._shutdown_deadline is None:
                self._accepting = False
                self._allow_nested_submissions = normalized_timeout > 0.0
                self._shutdown_deadline = time.monotonic() + normalized_timeout
            futures = tuple(self._futures)

        for future in futures:
            future.cancel()

    @property
    def remaining(self) -> float:
        """Return the remaining shared shutdown budget, or zero before shutdown."""
        with self._lock:
            deadline = self._shutdown_deadline
        if deadline is None:
            return 0.0
        return max(0.0, deadline - time.monotonic())

    @property
    def pending_count(self) -> int:
        """Return the number of tracked futures that have not completed."""
        with self._lock:
            return sum(not future.done() for future in self._futures)

    def wait_for_shutdown(self) -> bool:
        """Wait only until the shared deadline; never pretend running threads stopped."""
        with self._lock:
            deadline = self._shutdown_deadline
        if deadline is None:
            raise RuntimeError("begin_shutdown() must be called before waiting")

        while True:
            with self._lock:
                # A service may register a Future that was submitted just before
                # shutdown after the previous wait snapshot was taken. Re-snapshot
                # until no tracked work remains or the shared deadline expires.
                pending_futures = tuple(
                    future for future in self._futures if not future.done()
                )
                self._futures.intersection_update(pending_futures)
            if not pending_futures:
                return True

            remaining = max(0.0, deadline - time.monotonic())
            if remaining <= 0:
                logger.error(
                    "Background task shutdown incomplete | pending_futures=%s",
                    len(pending_futures),
                )
                return False
            wait(pending_futures, timeout=remaining)

    def shutdown(self, timeout: float) -> bool:
        """Stop admission, cancel queued work, and wait within one time budget."""
        self.begin_shutdown(timeout)
        return self.wait_for_shutdown()
