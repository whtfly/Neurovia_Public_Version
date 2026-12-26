"""Provider outcome collection and search diagnostics for MusicSearch."""

from __future__ import annotations

import logging
import time
from typing import Any

logger = logging.getLogger("music.provider")


def read_primary_provider(
    future: Any,
    provider: str,
    *,
    completed: bool,
    execution: Any,
    dependencies: Any,
    query: str,
    deadline_seconds: float | None = None,
) -> tuple[list[dict], Any, bool]:
    """Read one primary provider future and normalize timeout/error outcomes."""
    if completed:
        try:
            outcome = execution.read_provider_future(future, provider)
            return list(outcome.items), outcome, False
        except Exception as exc:
            outcome = dependencies.provider_outcome(
                provider=provider,
                status=dependencies.provider_status.ERROR,
                error_type=type(exc).__name__,
            )
            logger.exception(
                "[MUSIC][SOURCE][%s][ERROR] query_len=%s",
                provider.upper(),
                len(query),
            )
            return [], outcome, False

    outcome = dependencies.provider_outcome(
        provider=provider,
        status=dependencies.provider_status.TIMEOUT,
        error_type="ProviderTimeout",
        retryable=True,
    )
    logger.warning(
        "[MUSIC][SOURCE][%s][TIMEOUT] query_len=%s deadline=%ss",
        provider.upper(),
        len(query),
        (
            deadline_seconds
            if deadline_seconds is not None
            else dependencies.provider_search_timeout + dependencies.provider_search_grace
        ),
    )
    return [], outcome, True


def log_search_summary(
    provider_outcomes: list[Any],
    *,
    provider_started_at: dict[str, float],
    search_started_at: float,
    timed_out_sources: list[str],
    result_count: int,
    query: str,
    dependencies: Any,
) -> None:
    """Emit per-provider diagnostics and the aggregate search status."""
    for outcome in provider_outcomes:
        status_value = str(getattr(outcome.status, "value", outcome.status)).casefold()
        if (
            status_value == "timeout" or outcome.error_type == "ProviderTimeout"
        ) and outcome.provider not in timed_out_sources:
            timed_out_sources.append(outcome.provider)

    for outcome in provider_outcomes:
        legacy_status = getattr(outcome.status, "value", str(outcome.status))
        normalized_status = legacy_status
        provider_started = provider_started_at.get(
            outcome.provider,
            search_started_at,
        )
        logger.info(
            "[MUSIC][AUDIO][PROVIDER] provider=%s outcome=%s "
            "duration_ms=%.1f candidates_count=%s",
            outcome.provider,
            normalized_status,
            (time.monotonic() - provider_started) * 1000,
            len(outcome.items),
        )

    raw_candidate_count = sum(len(outcome.items) for outcome in provider_outcomes)
    status_values = {
        str(getattr(outcome.status, "value", outcome.status)).casefold()
        for outcome in provider_outcomes
    }
    has_provider_failure = bool(
        status_values
        & {
            "partial",
            "timeout",
            "rate_limited",
            "error",
            "cancelled",
        }
    )
    partial_degraded = bool(result_count and has_provider_failure)
    rate_limited_sources = [
        outcome.provider
        for outcome in provider_outcomes
        if str(getattr(outcome.status, "value", outcome.status)).casefold()
        == "rate_limited"
        or getattr(outcome, "error_type", None) in {"RateLimited", "ProviderCooldown"}
    ]
    search_status = (
        "PARTIAL"
        if result_count and has_provider_failure
        else "SUCCESS"
        if result_count
        else "TIMEOUT"
        if timed_out_sources
        else "RATE_LIMITED"
        if rate_limited_sources
        else "CANCELLED"
        if "cancelled" in status_values
        else "ERROR"
        if has_provider_failure
        else "FILTERED"
        if raw_candidate_count
        else "NO_RESULTS"
    )
    logger.info(
        "[MUSIC][SEARCH][%s] query_len=%s candidates_received=%s "
        "results=%s timed_out=%s rate_limited=%s partial_degraded=%s",
        search_status,
        len(query),
        raw_candidate_count,
        result_count,
        ",".join(timed_out_sources) or "none",
        ",".join(rate_limited_sources) or "none",
        partial_degraded,
    )
