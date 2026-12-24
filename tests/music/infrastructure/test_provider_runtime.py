from music.infrastructure.provider_runtime import (
    CircuitState,
    ProviderCircuitBreaker as _ProviderCircuitBreaker,
    _provider_circuit_breaker,
)


def test_provider_circuit_breaker_opens_after_consecutive_failures_and_recovers():
    now = [100.0]
    breaker = _ProviderCircuitBreaker(
        failure_threshold=2,
        cooldown_seconds=30.0,
        clock=lambda: now[0],
    )

    assert breaker.is_available()
    assert not breaker.record_failure()
    assert breaker.is_available()
    assert breaker.record_failure()
    assert not breaker.is_available()

    now[0] += 29.0
    assert not breaker.is_available()
    now[0] += 1.0
    assert breaker.is_available()

    assert breaker.record_failure()
    assert breaker.state is CircuitState.OPEN
    assert not breaker.is_available()
    breaker.record_success()
    assert breaker.state is CircuitState.CLOSED
    assert breaker.is_available()


def test_provider_circuit_breaker_uses_longer_server_retry_window():
    now = [10.0]
    breaker = _ProviderCircuitBreaker(
        failure_threshold=1,
        cooldown_seconds=20.0,
        clock=lambda: now[0],
    )

    assert breaker.record_failure(cooldown_seconds=90.0)
    now[0] += 30.0
    assert not breaker.is_available()
    now[0] += 60.0
    assert breaker.is_available()


def test_yt_dlp_logger_suppresses_internal_progress_and_expected_format_noise(caplog):
    import logging

    from music.infrastructure.provider_runtime import _YtDlpLogger

    adapter = _YtDlpLogger()
    with caplog.at_level(logging.DEBUG, logger="music.provider"):
        adapter.debug("[youtube] Downloading webpage")
        adapter.warning(
            "[youtube] Some ios client https formats have been skipped as they "
            "are missing a URL. YouTube may have enabled the SABR-only streaming experiment"
        )
        adapter.warning("Only images are available for download")
        adapter.error(
            "ERROR: [youtube] Requested format is not available. "
            "Use --list-formats for a list of available formats"
        )

    assert caplog.records == []


def test_yt_dlp_logger_keeps_actionable_provider_failures(caplog):
    import logging

    from music.infrastructure.provider_runtime import _YtDlpLogger

    adapter = _YtDlpLogger()
    with caplog.at_level(logging.DEBUG, logger="music.provider"):
        adapter.warning("Provider returned an unexpected warning")
        adapter.error("Unexpected extractor failure")

    assert any(record.levelno == logging.WARNING for record in caplog.records)
    assert any(record.levelno == logging.ERROR for record in caplog.records)


def test_yt_dlp_logger_sanitizes_secrets_urls_and_multiline_messages():
    from music.infrastructure.provider_runtime import _YtDlpLogger

    message = (
        "\x1b[31mERROR:\x1b[0m api_key=private-api-key "
        "token=private-token https://user:password@example.com/watch?v=private "
        "8.8.8.8 C:\\Users\\Alice\\secret\n"
        "second-line-secret"
    )

    sanitized = _YtDlpLogger._sanitize(message)

    assert sanitized.startswith("ERROR:")
    assert "[url]" in sanitized
    assert "private-api-key" not in sanitized
    assert "private-token" not in sanitized
    assert "password" not in sanitized
    assert "https://" not in sanitized
    assert "8.8.8.8" not in sanitized
    assert "C:\\Users\\Alice" not in sanitized
    assert "second-line-secret" not in sanitized
    assert "\x1b" not in sanitized


def test_yt_dlp_logger_sanitized_output_is_limited_to_300_characters():
    from music.infrastructure.provider_runtime import _YtDlpLogger

    assert len(_YtDlpLogger._sanitize("x" * 500)) == 300


def test_yt_dlp_logger_strips_ansi_before_classifying_transient_error(caplog):
    import logging

    from music.infrastructure.provider_runtime import _YtDlpLogger

    with caplog.at_level(logging.DEBUG, logger="music.provider"):
        _YtDlpLogger().error("\x1b[31mERROR:\x1b[0m Read timed out token=private-token")

    assert len(caplog.records) == 1
    assert caplog.records[0].levelno == logging.WARNING
    assert "private-token" not in caplog.text
    assert "ERROR:" not in caplog.text


def test_provider_circuits_are_isolated_by_operation():
    search = _provider_circuit_breaker("YouTube", "search")
    download = _provider_circuit_breaker("YouTube", "download")
    search.record_success()
    download.record_success()

    assert search is not download
    search.record_failure()
    search.record_failure(cooldown_seconds=10)

    assert not search.is_available()
    assert download.is_available()


def test_half_open_circuit_admits_exactly_one_probe():
    now = [0.0]
    breaker = _ProviderCircuitBreaker(
        failure_threshold=1,
        cooldown_seconds=5.0,
        probe_timeout_seconds=2.0,
        clock=lambda: now[0],
    )

    assert breaker.record_failure()
    assert not breaker.is_available()
    now[0] = 5.0
    assert breaker.is_available()
    assert breaker.state is CircuitState.HALF_OPEN
    assert not breaker.is_available()

    breaker.record_success()
    assert breaker.state is CircuitState.CLOSED
    assert breaker.is_available()


def test_provider_runtime_classifies_requests_style_5xx_errors():
    from music.infrastructure.provider_runtime import _YtDlpLogger

    assert _YtDlpLogger._is_server_error(
        "503 Server Error: Service Unavailable for url"
    )
    assert _YtDlpLogger._is_server_error("504 Server Error: Gateway Timeout for url")


def test_provider_circuit_open_outcome_exposes_retry_after():
    from music.domain.results.provider_outcome import ProviderStatus
    from music.infrastructure.provider_runtime import (
        _provider_circuit_breaker,
        provider_circuit_open_outcome,
    )

    breaker = _provider_circuit_breaker("YouTube", "download")
    breaker.record_success()
    try:
        breaker.record_failure(cooldown_seconds=30.0)
        breaker.record_failure(cooldown_seconds=30.0)
        outcome = provider_circuit_open_outcome("YouTube", "download")
        assert outcome.status is ProviderStatus.RATE_LIMITED
        assert outcome.error_type == "CircuitBreakerOpen"
        assert outcome.retryable
        assert outcome.retry_after_seconds > 0
    finally:
        breaker.record_success()


def test_abandoned_half_open_probe_can_be_retried_without_waiting_for_probe_timeout():
    now = [0.0]
    breaker = _ProviderCircuitBreaker(
        failure_threshold=1,
        cooldown_seconds=5.0,
        probe_timeout_seconds=30.0,
        clock=lambda: now[0],
    )

    assert breaker.record_failure()
    assert not breaker.is_available()
    now[0] = 5.0
    assert breaker.is_available()
    assert not breaker.is_available()

    assert breaker.abandon_probe()
    assert breaker.is_available()
    assert not breaker.is_available()
    breaker.record_success()


def test_half_open_probe_can_only_be_abandoned_by_its_owner_thread():
    import threading

    now = [0.0]
    breaker = _ProviderCircuitBreaker(
        failure_threshold=1,
        cooldown_seconds=5.0,
        probe_timeout_seconds=30.0,
        clock=lambda: now[0],
    )
    assert breaker.record_failure()
    assert not breaker.is_available()
    now[0] = 5.0
    assert breaker.is_available()

    abandoned = []
    thread = threading.Thread(target=lambda: abandoned.append(breaker.abandon_probe()))
    thread.start()
    thread.join(timeout=1)

    assert abandoned == [False]
    assert not breaker.is_available()
    assert breaker.abandon_probe()
    assert breaker.is_available()
    breaker.record_success()
