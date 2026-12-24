"""LRCLIB HTTP transport with shared throttling and typed outcomes."""

from __future__ import annotations

from collections.abc import Callable
from datetime import datetime
from typing import Any

from music.domain.models.search_deadline import SearchDeadline
from music.domain.results.provider_outcome import ProviderOutcome, ProviderStatus

_PROVIDER = "LRCLIB"


def request_lrclib_outcome(
    url: str,
    *,
    params: dict[str, str] | None,
    cancel_event,
    deadline: SearchDeadline | None = None,
    semaphore,
    rate_lock,
    get_next_request_at: Callable[[], float],
    set_next_request_at: Callable[[float], None],
    get_retry_at: Callable[[], float],
    set_retry_at: Callable[[float], None],
    http_get: Callable[..., Any],
    request_exception: type[BaseException],
    parse_http_date: Callable[[str], datetime],
    monotonic: Callable[[], float],
    sleep: Callable[[float], None],
    wall_time: Callable[[], float],
    logger,
) -> ProviderOutcome:
    """Perform one request and retain why it did not produce a response."""
    if cancel_event is not None and cancel_event.is_set():
        return ProviderOutcome(_PROVIDER, ProviderStatus.CANCELLED)

    acquire_deadline = monotonic() + 3.0
    if deadline is not None:
        acquire_deadline = min(acquire_deadline, deadline.expires_at)
    acquired = False
    while not acquired:
        if cancel_event is not None and cancel_event.is_set():
            return ProviderOutcome(_PROVIDER, ProviderStatus.CANCELLED)
        remaining = acquire_deadline - monotonic()
        if remaining <= 0:
            logger.warning("LRCLIB concurrency limit reached.")
            return ProviderOutcome(
                _PROVIDER,
                ProviderStatus.TIMEOUT,
                error_type="ConcurrencyWaitTimeout",
                retryable=True,
            )
        acquired = semaphore.acquire(timeout=min(0.2, remaining))

    try:
        with rate_lock:
            now = monotonic()
            if now < get_retry_at():
                logger.info("LRCLIB request deferred until Retry-After expires.")
                return ProviderOutcome(
                    _PROVIDER,
                    ProviderStatus.RATE_LIMITED,
                    error_type="RateLimitCooldown",
                    retryable=True,
                )
            scheduled_at = max(now, get_next_request_at())
            wait_seconds = scheduled_at - now
            if deadline is not None and scheduled_at >= deadline.expires_at:
                return ProviderOutcome(
                    _PROVIDER,
                    ProviderStatus.TIMEOUT,
                    error_type="DeadlineBeforeRateLimitSlot",
                    retryable=True,
                )
            set_next_request_at(scheduled_at + 0.7)

        if wait_seconds:
            if deadline is not None:
                wait_seconds = min(
                    wait_seconds, deadline.remaining_seconds(now=monotonic())
                )
            if cancel_event is not None:
                if cancel_event.wait(wait_seconds):
                    return ProviderOutcome(_PROVIDER, ProviderStatus.CANCELLED)
            else:
                sleep(wait_seconds)

        if cancel_event is not None and cancel_event.is_set():
            return ProviderOutcome(_PROVIDER, ProviderStatus.CANCELLED)
        if deadline is not None and deadline.expired(now=monotonic()):
            return ProviderOutcome(
                _PROVIDER,
                ProviderStatus.TIMEOUT,
                error_type="DeadlineDuringRateLimitWait",
                retryable=True,
            )
        with rate_lock:
            if monotonic() < get_retry_at():
                return ProviderOutcome(
                    _PROVIDER,
                    ProviderStatus.RATE_LIMITED,
                    error_type="RateLimitCooldown",
                    retryable=True,
                )

        request_timeout = (3.0, 8.0)
        if deadline is not None:
            remaining = deadline.remaining_seconds(now=monotonic())
            if remaining <= 0:
                return ProviderOutcome(
                    _PROVIDER,
                    ProviderStatus.TIMEOUT,
                    error_type="DeadlineBeforeHTTP",
                    retryable=True,
                )
            request_timeout = (
                min(3.0, remaining * 0.25),
                min(8.0, remaining * 0.75),
            )

        response = http_get(
            url,
            params=params,
            headers={"User-Agent": "Neurovia/1.0 (https://github.com/whtfly/Neurovia)"},
            timeout=request_timeout,
        )
        if deadline is not None and deadline.expired(now=monotonic()):
            return ProviderOutcome(
                _PROVIDER,
                ProviderStatus.TIMEOUT,
                error_type="DeadlineAfterHTTP",
                retryable=True,
            )

        if response.status_code in {429, 503}:
            retry_after = (getattr(response, "headers", {}) or {}).get(
                "Retry-After", "1"
            )
            try:
                retry_delay = max(1.0, float(retry_after))
            except (TypeError, ValueError):
                try:
                    retry_date = parse_http_date(retry_after)
                    retry_delay = max(1.0, retry_date.timestamp() - wall_time())
                except (TypeError, ValueError, OverflowError):
                    retry_delay = 1.0
            with rate_lock:
                set_retry_at(max(get_retry_at(), monotonic() + retry_delay))
            logger.warning(
                "LRCLIB temporarily throttled the request. status=%s retry_after=%s",
                response.status_code,
                retry_after,
            )
            return ProviderOutcome(
                _PROVIDER,
                ProviderStatus.RATE_LIMITED,
                error_type="RateLimited",
                retryable=True,
            )

        try:
            response.raise_for_status()
        except request_exception as exc:
            status_code = getattr(getattr(exc, "response", None), "status_code", None)
            if status_code == 404:
                return ProviderOutcome(
                    _PROVIDER,
                    ProviderStatus.EMPTY,
                    error_type="HTTP404",
                )
            if status_code == 408:
                return ProviderOutcome(
                    _PROVIDER,
                    ProviderStatus.TIMEOUT,
                    error_type="HTTP408",
                    retryable=True,
                )
            if status_code is not None and 400 <= status_code < 500:
                return ProviderOutcome(
                    _PROVIDER,
                    ProviderStatus.ERROR,
                    error_type=f"HTTP{status_code}",
                )
            raise

        if cancel_event is not None and cancel_event.is_set():
            return ProviderOutcome(_PROVIDER, ProviderStatus.CANCELLED)
        return ProviderOutcome(
            _PROVIDER,
            ProviderStatus.OK,
            items=(response,),
        )
    except request_exception as exc:
        logger.warning("LRCLIB request failed.", exc_info=True)
        timeout_type = type(exc).__name__
        retryable = True
        return ProviderOutcome(
            _PROVIDER,
            ProviderStatus.TIMEOUT
            if timeout_type.lower().endswith("timeout")
            else ProviderStatus.ERROR,
            error_type=timeout_type,
            retryable=retryable,
        )
    finally:
        semaphore.release()


def search_lrclib_outcome(
    params: dict[str, str],
    *,
    request: Callable[..., ProviderOutcome],
    cancel_event=None,
    deadline: SearchDeadline | None = None,
    logger,
) -> ProviderOutcome:
    """Search LRCLIB while preserving transport and payload failures."""
    outcome = request(
        "https://lrclib.net/api/search",
        params=params,
        cancel_event=cancel_event,
        deadline=deadline,
    )
    if outcome.status is not ProviderStatus.OK:
        if (
            outcome.status is ProviderStatus.ERROR
            and isinstance(outcome.error_type, str)
            and "timeout" in outcome.error_type.casefold()
        ):
            return ProviderOutcome(
                _PROVIDER,
                ProviderStatus.TIMEOUT,
                error_type=outcome.error_type,
                retryable=True,
                retry_after_seconds=outcome.retry_after_seconds,
                duration_ms=outcome.duration_ms,
                metadata=outcome.metadata,
            )
        return outcome
    if not outcome.items:
        return ProviderOutcome(
            _PROVIDER,
            ProviderStatus.ERROR,
            error_type="MissingTransportResponse",
        )
    if all(isinstance(item, dict) for item in outcome.items):
        return ProviderOutcome.from_items(
            _PROVIDER,
            [dict(item) for item in outcome.items[:20]],
        )

    response = outcome.items[0]
    json_loader = getattr(response, "json", None)
    if not callable(json_loader):
        return ProviderOutcome(
            _PROVIDER,
            ProviderStatus.ERROR,
            error_type="MissingJSONDecoder",
        )
    try:
        payload = json_loader()
    except Exception:
        logger.warning("LRCLIB returned invalid JSON.", exc_info=True)
        return ProviderOutcome(
            _PROVIDER,
            ProviderStatus.ERROR,
            error_type="MalformedJSON",
        )
    if not isinstance(payload, list):
        logger.warning("LRCLIB returned an unexpected search payload.")
        return ProviderOutcome(
            _PROVIDER,
            ProviderStatus.ERROR,
            error_type="InvalidSearchPayload",
        )

    bounded = payload[:20]
    records = [item for item in bounded if isinstance(item, dict)]
    if len(records) != len(bounded):
        logger.warning(
            "LRCLIB search contained malformed records. valid=%s total=%s",
            len(records),
            len(bounded),
        )
        # Keep valid records usable while retaining a diagnostic marker.
        return ProviderOutcome(
            _PROVIDER,
            ProviderStatus.PARTIAL,
            items=tuple(records),
            error_type="MalformedSearchRecords",
        )
    return ProviderOutcome.from_items(_PROVIDER, records)
