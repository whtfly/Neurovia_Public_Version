"""Executor admission and typed provider-outcome compatibility helpers."""

from __future__ import annotations

import contextvars
import logging
import threading
from typing import Any

from music.domain.results.provider_outcome import ProviderOutcome, ProviderStatus

logger = logging.getLogger("music.provider")


def submit_with_context(service, executor, function, *args, **kwargs):
    """Submit work with request context and register its Future lifecycle."""
    context = contextvars.copy_context()
    return service._task_supervisor.submit(
        executor,
        context.run,
        function,
        *args,
        **kwargs,
    )


def coerce_provider_outcome(provider: str, value: Any) -> ProviderOutcome:
    """Accept raw list Futures used by older callers and test doubles."""
    if isinstance(value, ProviderOutcome):
        return value
    return ProviderOutcome.from_items(provider, value)


def invoke_provider_outcome(
    service,
    provider: str,
    method,
    *args,
    **kwargs,
) -> ProviderOutcome:
    """Adapt a legacy list-returning provider using an explicit result callback."""
    recorded = None

    def record(status, *, error_type=None, retryable=False):
        nonlocal recorded
        recorded = (status, error_type, retryable)

    try:
        import inspect

        parameters = inspect.signature(method).parameters
        if "outcome_recorder" in parameters or any(
            parameter.kind is inspect.Parameter.VAR_KEYWORD
            for parameter in parameters.values()
        ):
            kwargs["outcome_recorder"] = record
        items = method(*args, **kwargs)
    except Exception as exc:
        logger.exception("[MUSIC][PROVIDER][SYSTEM_ERROR] provider=%s", provider)
        return ProviderOutcome(
            provider=provider,
            status=ProviderStatus.ERROR,
            error_type=type(exc).__name__,
        )

    if recorded is None:
        return ProviderOutcome.from_items(provider, items)
    status, error_type, retryable = recorded
    return ProviderOutcome.from_items(
        provider,
        items,
        status=status,
        error_type=error_type,
        retryable=retryable,
    )


def submit_candidate_provider(service, function, *args, **kwargs):
    """Submit provider work only when an instance-level task slot is available."""
    slots = service._candidate_task_slots
    if not slots.acquire(blocking=False):
        return None

    release_lock = threading.Lock()
    released = False

    def release_slot(_future=None):
        nonlocal released
        with release_lock:
            if released:
                return
            released = True
        slots.release()

    def run():
        return function(*args, **kwargs)

    try:
        future = submit_with_context(service, service._candidate_executor, run)
    except Exception as exc:
        release_slot()
        logger.warning(
            "[MUSIC][CANDIDATE][SUBMIT_REJECTED] error=%s",
            type(exc).__name__,
        )
        return None
    future.add_done_callback(release_slot)
    return future
