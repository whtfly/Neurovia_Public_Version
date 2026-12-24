"""Bounded asynchronous mandatory-subscription checks."""

from __future__ import annotations

import logging
import math
import threading
from collections import OrderedDict
from concurrent.futures import CancelledError, Future, ThreadPoolExecutor
from dataclasses import dataclass, field
from time import monotonic
from typing import Callable

import config

logger = logging.getLogger("neurovia.subscription")

_CACHE_TTL_SECONDS = 300
_MAX_CACHE_ENTRIES = 10_000
_MAX_CONCURRENT_CHECKS = 4
_CHECK_WAIT_SECONDS = 3.0
_UNAVAILABLE_RETRY_SECONDS = 5.0
_MAX_RETRY_ENTRIES = 10_000


@dataclass(slots=True)
class _SubscriptionFlight:
    event: threading.Event = field(default_factory=threading.Event)
    results: list[str] = field(default_factory=list)
    timed_out: bool = False


class SubscriptionService:
    """Check channel membership without blocking Telegram polling threads."""

    def __init__(
        self,
        member_checker: Callable,
        *,
        channel_id=None,
        channel_url=None,
        ttl_seconds: float = _CACHE_TTL_SECONDS,
        max_concurrent_checks: int = _MAX_CONCURRENT_CHECKS,
        check_timeout: float = _CHECK_WAIT_SECONDS,
    ) -> None:
        if (
            isinstance(ttl_seconds, bool)
            or not isinstance(ttl_seconds, (int, float))
        ):
            raise ValueError("ttl_seconds must be finite and positive")
        try:
            ttl = float(ttl_seconds)
        except (OverflowError, ValueError) as exc:
            raise ValueError("ttl_seconds must be finite and positive") from exc
        if not math.isfinite(ttl) or ttl <= 0:
            raise ValueError("ttl_seconds must be finite and positive")
        if (
            not isinstance(max_concurrent_checks, int)
            or isinstance(max_concurrent_checks, bool)
            or max_concurrent_checks < 1
        ):
            raise ValueError("max_concurrent_checks must be a positive integer")
        if (
            isinstance(check_timeout, bool)
            or not isinstance(check_timeout, (int, float))
        ):
            raise ValueError("check_timeout must be finite and positive")
        try:
            request_timeout = float(check_timeout)
        except (OverflowError, ValueError) as exc:
            raise ValueError("check_timeout must be finite and positive") from exc
        if (
            not math.isfinite(request_timeout)
            or request_timeout <= 0
            or request_timeout > threading.TIMEOUT_MAX
        ):
            raise ValueError("check_timeout must be finite and positive")
        self.member_checker = member_checker
        self.channel_id = channel_id if channel_id is not None else config.REQUIRED_CHANNEL_ID
        self.channel_url = channel_url if channel_url is not None else config.REQUIRED_CHANNEL_URL
        self.ttl_seconds = ttl
        self._check_timeout = request_timeout
        self._lock = threading.Lock()
        self._cache: OrderedDict[int, tuple[float, bool]] = OrderedDict()
        self._inflight: dict[int, _SubscriptionFlight] = {}
        self._retry_after: OrderedDict[int, float] = OrderedDict()
        self._check_slots = threading.BoundedSemaphore(max_concurrent_checks)
        self._executor = ThreadPoolExecutor(
            max_workers=max_concurrent_checks,
            thread_name_prefix="neurovia-sub-check",
        )
        self._futures: set[Future] = set()
        self._shutdown = False

    @property
    def enabled(self) -> bool:
        """Return whether mandatory channel membership checks are configured."""
        return bool(self.channel_id)

    def invalidate(self, user_id: int) -> None:
        """Drop one cached membership result so the next check reaches Telegram."""
        with self._lock:
            self._cache.pop(user_id, None)

    @staticmethod
    def _is_member(member) -> bool:
        status = getattr(member, "status", None)
        if status in {"creator", "administrator", "member"}:
            return True
        return status == "restricted" and getattr(member, "is_member", False) is True

    def _remember_result(
        self,
        user_id: int,
        flight: _SubscriptionFlight,
        result: str,
    ) -> None:
        with self._lock:
            if self._inflight.get(user_id) is not flight:
                return
            if flight.timed_out:
                self._inflight.pop(user_id, None)
                flight.event.set()
                return
            if result in {"subscribed", "not_subscribed"}:
                self._cache[user_id] = (
                    monotonic() + self.ttl_seconds,
                    result == "subscribed",
                )
                self._cache.move_to_end(user_id)
                self._retry_after.pop(user_id, None)
                while len(self._cache) > _MAX_CACHE_ENTRIES:
                    self._cache.popitem(last=False)
            else:
                self._retry_after[user_id] = monotonic() + _UNAVAILABLE_RETRY_SECONDS
                self._retry_after.move_to_end(user_id)
                while len(self._retry_after) > _MAX_RETRY_ENTRIES:
                    self._retry_after.popitem(last=False)
            flight.results.append(result)
            self._inflight.pop(user_id, None)
            flight.event.set()

    def _run_check(self, user_id: int, flight: _SubscriptionFlight) -> None:
        result = "unavailable"
        try:
            member = self.member_checker(self.channel_id, user_id)
            result = "subscribed" if self._is_member(member) else "not_subscribed"
        except Exception as exc:
            logger.warning(
                "subscription.check_unavailable | channel_id=%s user_id=%s error_type=%s",
                self.channel_id,
                user_id,
                type(exc).__name__,
                exc_info=True,
            )
        finally:
            self._check_slots.release()
            self._remember_result(user_id, flight, result)

    def _discard_future(self, future: Future) -> None:
        with self._lock:
            self._futures.discard(future)

    def check(self, user_id: int, *, force: bool = False) -> str:
        """Return subscribed/not_subscribed/checking/unavailable within a fixed wait."""
        if not self.enabled:
            return "subscribed"

        with self._lock:
            if self._shutdown:
                return "unavailable"
            flight = self._inflight.get(user_id)
            is_owner = flight is None
            if is_owner:
                now = monotonic()
                if not force:
                    cached = self._cache.get(user_id)
                    if cached is not None:
                        expires_at, is_member = cached
                        if now < expires_at:
                            self._cache.move_to_end(user_id)
                            return "subscribed" if is_member else "not_subscribed"
                        self._cache.pop(user_id, None)
                    retry_at = self._retry_after.get(user_id)
                    if retry_at is not None:
                        if now < retry_at:
                            return "unavailable"
                        self._retry_after.pop(user_id, None)
                flight = _SubscriptionFlight()
                self._inflight[user_id] = flight

        event = flight.event
        result_box = flight.results
        if is_owner:
            if not self._check_slots.acquire(blocking=False):
                self._remember_result(user_id, flight, "unavailable")
                return "unavailable"
            with self._lock:
                if self._shutdown or self._inflight.get(user_id) is not flight:
                    self._check_slots.release()
                    return "unavailable"
                try:
                    future = self._executor.submit(self._run_check, user_id, flight)
                except RuntimeError:
                    self._check_slots.release()
                    future = None
                if future is not None:
                    self._futures.add(future)
            if future is None:
                self._remember_result(user_id, flight, "unavailable")
                return "unavailable"
            future.add_done_callback(self._discard_future)

        wait_seconds = self._check_timeout if is_owner else min(0.1, self._check_timeout)
        if not event.wait(wait_seconds):
            if not is_owner:
                return "checking"
            with self._lock:
                if self._inflight.get(user_id) is flight:
                    flight.timed_out = True
                    result_box.append("unavailable")
                    self._retry_after[user_id] = monotonic() + _UNAVAILABLE_RETRY_SECONDS
                    self._retry_after.move_to_end(user_id)
                    while len(self._retry_after) > _MAX_RETRY_ENTRIES:
                        self._retry_after.popitem(last=False)
                    event.set()
                elif result_box:
                    return result_box[0]
            logger.warning(
                "subscription.check_deadline_exceeded | user_id=%s timeout=%.2f",
                user_id,
                self._check_timeout,
            )
            return "unavailable"
        return result_box[0] if result_box else "unavailable"

    def begin_shutdown(self) -> None:
        """Reject new membership checks and cancel queued executor work."""
        with self._lock:
            self._shutdown = True
            for flight in self._inflight.values():
                flight.event.set()
            self._inflight.clear()
        self._executor.shutdown(wait=False, cancel_futures=True)

    def wait_for_shutdown(self, wait_timeout: float = 2.0) -> bool:
        """Wait for active Telegram membership checks within a fixed deadline."""
        if (
            isinstance(wait_timeout, bool)
            or not isinstance(wait_timeout, (int, float))
        ):
            raise ValueError("wait_timeout must be finite and non-negative")
        try:
            timeout = float(wait_timeout)
        except (OverflowError, ValueError) as exc:
            raise ValueError(
                "wait_timeout must be finite and non-negative"
            ) from exc
        if (
            not math.isfinite(timeout)
            or timeout < 0
            or timeout > threading.TIMEOUT_MAX
        ):
            raise ValueError("wait_timeout must be finite and non-negative")
        with self._lock:
            futures = tuple(self._futures)
        deadline = monotonic() + timeout
        for future in futures:
            try:
                future.result(timeout=max(0.0, deadline - monotonic()))
            except (Exception, CancelledError):
                if not future.done():
                    break
        return all(future.done() for future in futures)

    def shutdown(self, wait_timeout: float = 2.0) -> bool:
        """Signal shutdown and wait no longer than the supplied timeout."""
        self.begin_shutdown()
        return self.wait_for_shutdown(wait_timeout)


__all__ = ["SubscriptionService"]
