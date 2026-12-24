"""Tests for provider outcome collection and search diagnostics."""

import logging
from types import SimpleNamespace

from music.application.music_search_reporting import (
    log_search_summary,
    read_primary_provider,
)


def _dependencies():
    return SimpleNamespace(
        provider_outcome=lambda **kwargs: SimpleNamespace(
            items=[],
            provider=kwargs["provider"],
            status=kwargs["status"],
            error_type=kwargs.get("error_type"),
        ),
        provider_status=SimpleNamespace(
            ERROR="error",
            TIMEOUT="timeout",
        ),
        provider_search_timeout=8.0,
        provider_search_grace=1.0,
    )


def test_read_primary_provider_returns_normalized_items():
    outcome = SimpleNamespace(items=[{"url": "https://example.test/track"}])
    execution = SimpleNamespace(read_provider_future=lambda future, provider: outcome)

    items, actual_outcome, timed_out = read_primary_provider(
        object(),
        "YouTube",
        completed=True,
        execution=execution,
        dependencies=_dependencies(),
        query="query",
    )

    assert items == outcome.items
    assert actual_outcome is outcome
    assert not timed_out


def test_read_primary_provider_marks_unfinished_future_as_timeout():
    items, outcome, timed_out = read_primary_provider(
        object(),
        "SoundCloud",
        completed=False,
        execution=SimpleNamespace(),
        dependencies=_dependencies(),
        query="query",
    )

    assert items == []
    assert outcome.error_type == "ProviderTimeout"
    assert outcome.status == "timeout"
    assert timed_out


def test_log_search_summary_reports_provider_cooldown_as_rate_limited(caplog):
    caplog.set_level(logging.INFO)
    outcome = SimpleNamespace(
        provider="SoundCloud",
        status="rate_limited",
        error_type="ProviderCooldown",
        items=[],
    )
    dependencies = SimpleNamespace(
        provider_status=SimpleNamespace(
            TIMEOUT="timeout",
            ERROR="error",
        )
    )

    log_search_summary(
        [outcome],
        provider_started_at={"SoundCloud": 10.0},
        search_started_at=10.0,
        timed_out_sources=[],
        result_count=0,
        query="query",
        dependencies=dependencies,
    )

    assert "RATE_LIMITED" in caplog.text
    assert "rate_limited=SoundCloud" in caplog.text


def test_log_search_summary_reports_rate_limited_provider(caplog):
    caplog.set_level(logging.INFO)
    outcome = SimpleNamespace(
        provider="YouTube",
        status="rate_limited",
        error_type="RateLimited",
        items=[],
    )
    dependencies = SimpleNamespace(
        provider_status=SimpleNamespace(
            TIMEOUT="timeout",
            ERROR="error",
        )
    )

    log_search_summary(
        [outcome],
        provider_started_at={"YouTube": 10.0},
        search_started_at=10.0,
        timed_out_sources=[],
        result_count=0,
        query="query",
        dependencies=dependencies,
    )

    assert "RATE_LIMITED" in caplog.text
    assert "rate_limited=YouTube" in caplog.text


def test_partial_provider_outcome_is_considered_degraded_for_cache_policy():
    from types import SimpleNamespace

    from music.application.music_search import _provider_outcomes_are_degraded
    from music.domain.results.provider_outcome import ProviderStatus

    outcome = SimpleNamespace(provider="YouTube", status=ProviderStatus.PARTIAL)

    assert _provider_outcomes_are_degraded([outcome])


def test_successful_provider_outcomes_are_cacheable():
    from types import SimpleNamespace

    from music.application.music_search import _provider_outcomes_are_degraded
    from music.domain.results.provider_outcome import ProviderStatus

    outcomes = [
        SimpleNamespace(provider="YouTube", status=ProviderStatus.OK),
        SimpleNamespace(provider="SoundCloud", status=ProviderStatus.EMPTY),
    ]

    assert not _provider_outcomes_are_degraded(outcomes)


def test_timeout_rate_limit_error_and_cancelled_outcomes_are_not_cacheable():
    from music.application.music_search import _provider_outcomes_are_degraded
    from music.domain.results.provider_outcome import ProviderStatus

    for status in (
        ProviderStatus.TIMEOUT,
        ProviderStatus.RATE_LIMITED,
        ProviderStatus.ERROR,
        ProviderStatus.CANCELLED,
    ):
        outcome = SimpleNamespace(provider="YouTube", status=status)
        assert _provider_outcomes_are_degraded([outcome])


def test_search_summary_marks_successful_results_partial_when_provider_timed_out(
    caplog,
):
    caplog.set_level(logging.INFO)
    outcomes = [
        SimpleNamespace(
            provider="SoundCloud",
            status="ok",
            error_type=None,
            items=[{"url": "https://soundcloud.test/track"}],
        ),
        SimpleNamespace(
            provider="YouTube",
            status="timeout",
            error_type=None,
            items=[],
        ),
    ]

    log_search_summary(
        outcomes,
        provider_started_at={"SoundCloud": 10.0, "YouTube": 10.0},
        search_started_at=10.0,
        timed_out_sources=[],
        result_count=1,
        query="query",
        dependencies=_dependencies(),
    )

    assert "[MUSIC][SEARCH][PARTIAL]" in caplog.text
    assert "timed_out=YouTube" in caplog.text
    assert "partial_degraded=True" in caplog.text


def test_search_summary_reports_rate_limit_status_without_legacy_error_type(caplog):
    caplog.set_level(logging.INFO)
    outcome = SimpleNamespace(
        provider="YouTube",
        status="rate_limited",
        error_type=None,
        items=[],
    )

    log_search_summary(
        [outcome],
        provider_started_at={"YouTube": 10.0},
        search_started_at=10.0,
        timed_out_sources=[],
        result_count=0,
        query="query",
        dependencies=_dependencies(),
    )

    assert "[MUSIC][SEARCH][RATE_LIMITED]" in caplog.text
    assert "rate_limited=YouTube" in caplog.text


def test_search_summary_marks_partial_provider_outcome_as_degraded(caplog):
    caplog.set_level(logging.INFO)
    outcome = SimpleNamespace(
        provider="YouTube",
        status="partial",
        error_type=None,
        items=[{"url": "https://youtube.test/partial"}],
    )

    log_search_summary(
        [outcome],
        provider_started_at={"YouTube": 10.0},
        search_started_at=10.0,
        timed_out_sources=[],
        result_count=1,
        query="query",
        dependencies=_dependencies(),
    )

    assert "[MUSIC][SEARCH][PARTIAL]" in caplog.text
    assert "partial_degraded=True" in caplog.text
