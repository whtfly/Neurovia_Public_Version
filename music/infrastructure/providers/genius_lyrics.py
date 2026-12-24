"""Genius provider call gate with deadline, cancellation and outcome tracking."""

from __future__ import annotations

from collections.abc import Callable
import math
from typing import Any

from music.infrastructure.providers.genius_http_client import (
    GeniusHttpClient,
    GeniusProviderError,
)

from music.domain.results.provider_outcome import ProviderStatus


def call_genius(
    method: Callable[..., Any],
    *args,
    semaphore,
    outcome_recorder=None,
    request_exception: type[BaseException],
    monotonic: Callable[[], float],
    cancel_event=None,
    deadline: float | None = None,
    **kwargs,
):
    """Call one Genius method while preserving shared concurrency semantics."""
    def record(status, error_type=None, retryable=False):
        if outcome_recorder is not None:
            outcome_recorder(
                status,
                error_type=error_type,
                retryable=retryable,
            )

    acquire_deadline = monotonic() + 2.0
    if deadline is not None:
        acquire_deadline = min(acquire_deadline, deadline)
    acquired = False
    while not acquired:
        if cancel_event is not None and cancel_event.is_set():
            record(ProviderStatus.CANCELLED, "SearchCancelled", False)
            return None
        remaining = acquire_deadline - monotonic()
        if remaining <= 0:
            record(ProviderStatus.TIMEOUT, "TimeoutError", True)
            if deadline is not None and monotonic() >= deadline:
                return None
            raise TimeoutError("Genius concurrency limit reached")
        acquired = semaphore.acquire(timeout=min(0.25, remaining))

    try:
        if cancel_event is not None and cancel_event.is_set():
            record(ProviderStatus.CANCELLED, "SearchCancelled", False)
            return None
        if deadline is not None and monotonic() >= deadline:
            record(ProviderStatus.TIMEOUT, "DeadlineExceeded", True)
            return None
        result = method(*args, **kwargs)
        if cancel_event is not None and cancel_event.is_set():
            record(ProviderStatus.CANCELLED, "SearchCancelled", False)
            return None
        if deadline is not None and monotonic() >= deadline:
            record(ProviderStatus.TIMEOUT, "DeadlineExceeded", True)
            return None
        return result
    except GeniusProviderError as exc:
        if exc.error_type == "SearchCancelled":
            status = ProviderStatus.CANCELLED
            retryable = False
        elif exc.status_code == 429:
            status = ProviderStatus.RATE_LIMITED
            retryable = exc.retryable
        else:
            status = ProviderStatus.ERROR
            retryable = exc.retryable
        record(status, exc.error_type, retryable)
        raise
    except (request_exception, TimeoutError) as exc:
        status = (
            ProviderStatus.TIMEOUT
            if isinstance(exc, TimeoutError) or type(exc).__name__.lower().endswith("timeout")
            else ProviderStatus.ERROR
        )
        record(status, type(exc).__name__, True)
        raise
    except Exception as exc:
        record(ProviderStatus.ERROR, type(exc).__name__, False)
        raise
    finally:
        semaphore.release()


def create_genius_client(token: str | None, *, timeout: float = 6.0, deadline=None, cancel_event=None):
    """Create a Genius client with a validated per-client transport timeout."""
    if not isinstance(token, str) or not token.strip():
        raise ValueError("Genius token is required")
    if (
        isinstance(timeout, bool)
        or not isinstance(timeout, (int, float))
        or not math.isfinite(timeout)
        or timeout <= 0
    ):
        raise ValueError("Genius timeout must be finite and positive")
    return GeniusHttpClient(
        token,
        timeout=float(timeout),
        deadline=deadline,
        cancel_event=cancel_event,
    )
