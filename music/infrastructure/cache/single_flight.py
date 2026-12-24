"""Thread-safe coalescing for identical in-flight music operations."""

from __future__ import annotations

import math
import threading
import time
from dataclasses import dataclass, field
from typing import Callable, Generic, TypeVar, cast

from music.domain.errors import SingleFlightCancelled, SingleFlightTimeout
from music.domain.models.search_deadline import SearchDeadline

K = TypeVar("K")
V = TypeVar("V")


@dataclass(slots=True)
class _InFlightCall(Generic[V]):
    event: threading.Event = field(default_factory=threading.Event)
    result: V | None = None
    error: BaseException | None = None
    waiters: int = 0
    completed_at: float | None = None


class SingleFlightGroup(Generic[K, V]):
    """Coalesce concurrent calls while keeping waiter cancellation independent.

    The leader executes the operation in its calling thread. Followers wait in
    short intervals so their own cancellation event and deadline remain
    responsive. A follower never sets or propagates cancellation to the shared
    operation; provider work must therefore carry its own bounded deadline.
    Completed calls are removed immediately and are not cached by this class.
    """

    def __init__(self, *, poll_interval: float = 0.1) -> None:
        if (
            isinstance(poll_interval, bool)
            or not isinstance(poll_interval, (int, float))
        ):
            raise ValueError("poll_interval must be finite and positive")
        try:
            interval = float(poll_interval)
        except (OverflowError, ValueError) as exc:
            raise ValueError("poll_interval must be finite and positive") from exc
        if (
            not math.isfinite(interval)
            or interval <= 0
            or interval > threading.TIMEOUT_MAX
        ):
            raise ValueError("poll_interval must be finite and positive")
        self._poll_interval = interval
        self._lock = threading.Lock()
        self._inflight: dict[K, _InFlightCall[V]] = {}

    def do(
        self,
        key: K,
        fn: Callable[[], V],
        *,
        deadline: SearchDeadline | None = None,
        cancel_event: threading.Event | None = None,
    ) -> V:
        """Run one operation per key and share its result with concurrent callers.

        Exceptions are delivered to callers already joined to the operation but
        are never retained: the next call after completion starts a fresh attempt.
        """
        if cancel_event is not None and cancel_event.is_set():
            raise SingleFlightCancelled("Single-flight wait was cancelled")
        if deadline is not None and deadline.expired():
            raise SingleFlightTimeout("Single-flight deadline expired")

        with self._lock:
            call = self._inflight.get(key)
            is_leader = call is None
            if call is None:
                call = _InFlightCall()
                self._inflight[key] = call
            call.waiters += 1

        try:
            if is_leader:
                try:
                    result = fn()
                except BaseException as exc:
                    call.error = exc
                    call.completed_at = time.monotonic()
                    call.event.set()
                    with self._lock:
                        if self._inflight.get(key) is call:
                            self._inflight.pop(key, None)
                    if isinstance(exc, Exception):
                        if cancel_event is not None and cancel_event.is_set():
                            raise SingleFlightCancelled(
                                "Single-flight wait was cancelled"
                            ) from exc
                        if (
                            deadline is not None
                            and call.completed_at > deadline.expires_at
                        ):
                            raise SingleFlightTimeout(
                                "Single-flight deadline expired"
                            ) from exc
                    raise
                else:
                    call.result = result
                    call.completed_at = time.monotonic()
                    call.event.set()
                    with self._lock:
                        if self._inflight.get(key) is call:
                            self._inflight.pop(key, None)
                    if cancel_event is not None and cancel_event.is_set():
                        raise SingleFlightCancelled("Single-flight wait was cancelled")
                    if deadline is not None and call.completed_at > deadline.expires_at:
                        raise SingleFlightTimeout("Single-flight deadline expired")
                    return result

            while not call.event.is_set():
                if cancel_event is not None and cancel_event.is_set():
                    raise SingleFlightCancelled("Single-flight wait was cancelled")
                timeout = self._poll_interval
                if deadline is not None:
                    remaining = deadline.remaining_seconds()
                    if remaining <= 0:
                        raise SingleFlightTimeout("Single-flight deadline expired")
                    timeout = min(timeout, remaining)
                call.event.wait(timeout)

            if cancel_event is not None and cancel_event.is_set():
                raise SingleFlightCancelled("Single-flight wait was cancelled")
            if (
                deadline is not None
                and call.completed_at is not None
                and call.completed_at > deadline.expires_at
            ):
                raise SingleFlightTimeout("Single-flight deadline expired")
            if call.error is not None:
                raise call.error
            return cast(V, call.result)
        finally:
            with self._lock:
                call.waiters -= 1
