"""Shared provider runtime limits and yt-dlp logging helpers."""

import logging
import math
import os
import re
import threading
import time
from collections import deque
from enum import Enum

import psutil

from core.privacy import sanitize_sensitive_text


logger = logging.getLogger("music.provider")

PROVIDER_SEARCH_TIMEOUT = 18.0
PROVIDER_SLOT_WAIT_TIMEOUT = 2.0
DOWNLOAD_SLOT_WAIT_TIMEOUT = 15.0
DOWNLOAD_TIMEOUT_SECONDS = 180.0
PROVIDER_SEARCH_GRACE = 0


class _ProviderRateLimiter:
    """Reserve evenly spaced request start times without holding a lock while waiting."""

    def __init__(self, min_interval_seconds: float) -> None:
        if min_interval_seconds < 0:
            raise ValueError("min_interval_seconds cannot be negative")
        self.min_interval_seconds = min_interval_seconds
        self._lock = threading.Lock()
        self._next_allowed_at = 0.0

    def acquire(
        self,
        *,
        cancel_event: threading.Event | None = None,
        timeout: float = 5.0,
    ) -> bool:
        """Acquire a provider rate slot within the supplied timeout."""
        now = time.monotonic()
        with self._lock:
            scheduled_at = max(now, self._next_allowed_at)
            if scheduled_at - now > timeout:
                return False
            self._next_allowed_at = scheduled_at + self.min_interval_seconds

        while True:
            if cancel_event is not None and cancel_event.is_set():
                return False
            remaining = scheduled_at - time.monotonic()
            if remaining <= 0:
                return True
            wait_for = min(0.25, remaining)
            if cancel_event is not None:
                if cancel_event.wait(wait_for):
                    return False
            else:
                time.sleep(wait_for)


class CircuitState(str, Enum):
    """Lifecycle state of one provider/operation circuit."""

    CLOSED = "closed"
    OPEN = "open"
    HALF_OPEN = "half_open"


class ProviderCircuitBreaker:
    """Thread-safe circuit breaker with a sliding failure window and one probe."""

    def __init__(
        self,
        *,
        failure_threshold: int = 2,
        failure_window_seconds: float = 120.0,
        cooldown_seconds: float = 90.0,
        probe_timeout_seconds: float = 30.0,
        clock=time.monotonic,
    ) -> None:
        if failure_threshold < 1 or any(
            not math.isfinite(float(value)) or float(value) <= 0
            for value in (
                failure_window_seconds,
                cooldown_seconds,
                probe_timeout_seconds,
            )
        ):
            raise ValueError("invalid provider circuit breaker limits")
        self.failure_threshold = failure_threshold
        self.failure_window_seconds = float(failure_window_seconds)
        self.cooldown_seconds = float(cooldown_seconds)
        self.probe_timeout_seconds = float(probe_timeout_seconds)
        self._clock = clock
        self._lock = threading.Lock()
        self._state = CircuitState.CLOSED
        self._failures: deque[float] = deque()
        self._open_until = 0.0
        self._probe_started_at: float | None = None
        self._probe_owner_thread_id: int | None = None

    @property
    def state(self) -> CircuitState:
        """Return the current state after applying time-based transitions."""
        with self._lock:
            now = self._clock()
            self._prune_failures(now)
            if self._state is CircuitState.OPEN and now >= self._open_until:
                return CircuitState.HALF_OPEN
            return self._state

    @property
    def retry_after_seconds(self) -> float:
        """Return the remaining cooldown, or zero when a probe is available."""
        now = self._clock()
        with self._lock:
            if self._state is CircuitState.OPEN:
                return max(0.0, self._open_until - now)
            if (
                self._state is CircuitState.HALF_OPEN
                and self._probe_started_at is not None
            ):
                return max(
                    0.0,
                    self.probe_timeout_seconds - (now - self._probe_started_at),
                )
            return 0.0

    def _prune_failures(self, now: float) -> None:
        cutoff = now - self.failure_window_seconds
        while self._failures and self._failures[0] < cutoff:
            self._failures.popleft()

    def is_available(self) -> bool:
        """Admit ordinary calls or exactly one half-open probe."""
        now = self._clock()
        with self._lock:
            self._prune_failures(now)
            if self._state is CircuitState.CLOSED:
                return True
            if self._state is CircuitState.OPEN:
                if now < self._open_until:
                    return False
                self._state = CircuitState.HALF_OPEN
                self._probe_started_at = now
                self._probe_owner_thread_id = threading.get_ident()
                return True
            if self._probe_started_at is None or (
                now - self._probe_started_at >= self.probe_timeout_seconds
            ):
                # A crashed/cancelled probe must not lock this provider forever.
                self._probe_started_at = now
                self._probe_owner_thread_id = threading.get_ident()
                return True
            return False

    def abandon_probe(self) -> bool:
        """Release a half-open probe that exited before recording an outcome."""
        with self._lock:
            if (
                self._state is not CircuitState.HALF_OPEN
                or self._probe_owner_thread_id != threading.get_ident()
            ):
                return False
            self._probe_started_at = None
            self._probe_owner_thread_id = None
            return True

    def record_failure(self, *, cooldown_seconds: float | None = None) -> bool:
        """Record a systemic failure and reopen after threshold or failed probe."""
        now = self._clock()
        with self._lock:
            self._prune_failures(now)
            self._failures.append(now)
            requested_duration = (
                self.cooldown_seconds
                if cooldown_seconds is None
                else float(cooldown_seconds)
            )
            duration = (
                requested_duration
                if math.isfinite(requested_duration) and requested_duration > 0
                else self.cooldown_seconds
            )
            if (
                self._state is CircuitState.HALF_OPEN
                or len(self._failures) >= self.failure_threshold
            ):
                self._state = CircuitState.OPEN
                self._open_until = now + duration
                self._probe_started_at = None
                self._probe_owner_thread_id = None
            return self._state is CircuitState.OPEN

    def record_success(self) -> None:
        """Close the circuit after a successful request or half-open probe."""
        with self._lock:
            self._state = CircuitState.CLOSED
            self._failures.clear()
            self._open_until = 0.0
            self._probe_started_at = None
            self._probe_owner_thread_id = None


# Compatibility name retained for tests and existing integrations.
_ProviderCircuitBreaker = ProviderCircuitBreaker
_PROVIDER_CIRCUIT_BREAKERS: dict[tuple[str, str], ProviderCircuitBreaker] = {}
_PROVIDER_CIRCUIT_BREAKERS_LOCK = threading.Lock()


def _provider_circuit_breaker(
    provider: str,
    operation: str = "search",
) -> ProviderCircuitBreaker:
    """Resolve the process-wide circuit for one provider operation."""
    normalized_provider = str(provider).strip().casefold()
    normalized_operation = str(operation).strip().casefold()
    if normalized_provider == "youtu.be":
        normalized_provider = "youtube"
    if normalized_provider not in {"youtube", "soundcloud", "genius", "lrclib"}:
        raise ValueError(f"Unsupported provider: {provider}")
    if not normalized_operation:
        raise ValueError("operation must not be empty")
    key = (normalized_provider, normalized_operation)
    with _PROVIDER_CIRCUIT_BREAKERS_LOCK:
        breaker = _PROVIDER_CIRCUIT_BREAKERS.get(key)
        if breaker is None:
            cooldown = (
                180.0
                if normalized_provider == "youtube"
                and normalized_operation == "download"
                else 90.0
                if normalized_provider == "youtube"
                else 60.0
            )
            breaker = ProviderCircuitBreaker(cooldown_seconds=cooldown)
            _PROVIDER_CIRCUIT_BREAKERS[key] = breaker
        return breaker


def provider_is_available(provider: str, operation: str = "search") -> bool:
    """Reserve provider capacity unless its operation circuit is open."""
    return _provider_circuit_breaker(provider, operation).is_available()


def record_provider_failure(
    provider: str,
    *,
    operation: str = "search",
    cooldown_seconds: float | None = None,
) -> bool:
    """Record a systemic failure for one operation and return whether it is open."""
    return _provider_circuit_breaker(provider, operation).record_failure(
        cooldown_seconds=cooldown_seconds
    )


def record_provider_success(provider: str, operation: str = "search") -> None:
    """Reset the consecutive-failure state for one provider operation."""
    _provider_circuit_breaker(provider, operation).record_success()


def abandon_provider_probe(provider: str, operation: str = "search") -> bool:
    """Release this thread's half-open probe when no provider outcome was recorded."""
    return _provider_circuit_breaker(provider, operation).abandon_probe()


_YOUTUBE_CIRCUIT_BREAKER = _provider_circuit_breaker("YouTube", "search")
_SOUNDCLOUD_CIRCUIT_BREAKER = _provider_circuit_breaker("SoundCloud", "search")


# Process-wide provider limits shared by all MusicService instances.
_YOUTUBE_METADATA_SEMAPHORE = threading.BoundedSemaphore(2)
_YOUTUBE_SEARCH_SEMAPHORE = threading.BoundedSemaphore(3)
_SOUNDCLOUD_SEARCH_SEMAPHORE = threading.BoundedSemaphore(3)
_DOWNLOAD_SEMAPHORE = threading.BoundedSemaphore(3)
_YOUTUBE_RATE_LIMITER = _ProviderRateLimiter(0.25)
_SOUNDCLOUD_RATE_LIMITER = _ProviderRateLimiter(0.4)


class _YtDlpLogger:
    """Route sanitized yt-dlp messages through the application logger."""

    @staticmethod
    def _sanitize(message: str) -> str:
        """Redact provider secrets and URLs from the first log line."""
        lines = str(message).splitlines()
        first_line = lines[0] if lines else ""
        sanitized = sanitize_sensitive_text(first_line)
        sanitized = re.sub(r"https?://\S+", "[url]", sanitized)
        return sanitized[:300]

    @staticmethod
    def _is_age_restriction(message: str) -> bool:
        normalized = str(message).casefold()
        return (
            "sign in to confirm your age" in normalized
            or "confirm your age" in normalized
            or "age-restricted" in normalized
        )

    @staticmethod
    def _is_expected_format_unavailable(message: str) -> bool:
        """Identify routine search/metadata cases with no downloadable audio."""
        normalized = " ".join(str(message).casefold().split())
        return any(
            marker in normalized
            for marker in (
                "only images are available for download",
                "requested format is not available",
                "formats have been skipped as they are missing a url",
                "sabr-only streaming experiment",
            )
        )

    @staticmethod
    def _is_rate_limit_error(message: str) -> bool:
        """Identify provider throttling so it is not logged as an application error."""
        normalized = str(message).casefold()
        return any(
            marker in normalized
            for marker in ("http error 429", "too many requests", "rate limit")
        )

    @staticmethod
    def _is_server_error(message: str) -> bool:
        """Identify transient upstream 5xx responses."""
        normalized = str(message).casefold()
        return any(
            marker in normalized
            for marker in (
                "http error 500",
                "http error 502",
                "http error 503",
                "http error 504",
                "500 server error",
                "502 server error",
                "502 bad gateway",
                "503 server error",
                "503 service unavailable",
                "504 server error",
                "504 gateway timeout",
            )
        )

    @staticmethod
    def _is_transient_network_error(message: str) -> bool:
        normalized = str(message).casefold()
        return any(
            marker in normalized
            for marker in (
                "read timed out",
                "connect timeout",
                "handshake operation timed out",
                "connection reset",
                "temporary failure in name resolution",
                "name or service not known",
            )
        )

    def debug(self, message: str) -> None:
        """Ignore yt-dlp's per-entry progress; application events are logged separately."""
        return

    def warning(self, message: str) -> None:
        """Keep actionable warnings, but suppress routine SABR/format diagnostics."""
        if self._is_expected_format_unavailable(message):
            return
        logger.warning("%s", self._sanitize(message))

    def error(self, message: str) -> None:
        """Classify and log a sanitized yt-dlp provider error."""
        if self._is_age_restriction(message) or self._is_expected_format_unavailable(
            message
        ):
            return
        if self._is_transient_network_error(message) or self._is_rate_limit_error(
            message
        ):
            first_line = self._sanitize(message)
            first_line = re.sub(r"^\s*ERROR:\s*", "", first_line, flags=re.IGNORECASE)
            logger.warning(
                "Временная сетевая ошибка yt-dlp: %s",
                first_line,
            )
            return
        logger.error("%s", self._sanitize(message))


class YtDlpOptionsBuilder:
    """Build isolated yt-dlp options without leaking proxy settings to other hosts."""

    def __init__(self, *, proxy, player_clients, node_path, ffmpeg_path) -> None:
        self._proxy = proxy
        # The legacy TV client may select slow/DRM-gated formats. Keep the
        # configured client order while excluding it from every yt-dlp path.
        self._player_clients = tuple(
            client for client in player_clients
            if str(client).strip().casefold() != "tv"
        ) or ("ios", "web")
        self._node_path = node_path
        self._ffmpeg_path = ffmpeg_path

    def build(self, options: dict) -> dict:
        """Apply executable, player-client and YouTube-only egress options."""
        youtube_egress = bool(options.pop("_neurovia_youtube_egress", False))
        options.pop("_neurovia_player_client_profile", None)
        extractor_args = options.setdefault("extractor_args", {})
        youtube_args = extractor_args.setdefault("youtube", {})
        youtube_args["player_client"] = list(self._player_clients)
        if youtube_egress and self._proxy:
            options["proxy"] = self._proxy
        if self._node_path:
            options["js_runtimes"] = {"node": {"path": str(self._node_path)}}
        if self._ffmpeg_path:
            options["ffmpeg_location"] = str(self._ffmpeg_path)
        return options


class FFmpegWatchdogCancelled(Exception):
    """Raised when cancellation kills an active yt-dlp FFmpeg child."""


class FFmpegWatchdogTimeout(TimeoutError):
    """Raised when the total download deadline kills an active FFmpeg child."""


class _FFmpegProcessWatchdog:
    """Find and terminate only the FFmpeg child belonging to one output path."""

    def __init__(
        self,
        output_path,
        *,
        cancel_event: threading.Event | None,
        timeout_seconds: float,
        started_at: float,
    ) -> None:
        self._output_name = os.path.normcase(str(output_path.name)).casefold()
        self._cancel_event = cancel_event
        self._deadline = started_at + timeout_seconds
        self._stop_event = threading.Event()
        self._reason_lock = threading.Lock()
        self._reason: str | None = None
        self._thread = threading.Thread(
            target=self._watch,
            name="music-ffmpeg-watchdog",
            daemon=True,
        )

    @property
    def reason(self) -> str | None:
        """Return the watchdog's first observed abort reason."""
        with self._reason_lock:
            return self._reason

    def start(self) -> None:
        """Start monitoring the current yt-dlp child-process tree."""
        self._thread.start()

    def _matching_processes(self):
        try:
            children = psutil.Process(os.getpid()).children(recursive=True)
        except psutil.Error:
            return ()
        matching = []
        for process in children:
            try:
                if "ffmpeg" not in process.name().casefold():
                    continue
                command_line = " ".join(process.cmdline())
                if (
                    self._output_name
                    and self._output_name in os.path.normcase(command_line).casefold()
                ):
                    matching.append(process)
            except (psutil.Error, OSError):
                continue
        return matching

    @staticmethod
    def _terminate(process) -> None:
        """Terminate a matching child, then force-kill it within a short bound."""
        try:
            process.terminate()
        except psutil.NoSuchProcess:
            return
        except psutil.Error:
            try:
                process.kill()
            except psutil.Error:
                return
        try:
            process.wait(timeout=0.25)
        except psutil.TimeoutExpired:
            try:
                process.kill()
                process.wait(timeout=0.25)
            except psutil.Error:
                return
        except psutil.Error:
            return

    def _abort(self, reason: str) -> None:
        with self._reason_lock:
            if self._reason is None:
                self._reason = reason
        # yt-dlp may spawn FFmpeg just after the first cancellation/deadline
        # observation. Keep scanning until the enclosing download exits.
        for process in self._matching_processes():
            self._terminate(process)

    def _watch(self) -> None:
        while not self._stop_event.wait(0.1):
            if self._cancel_event is not None and self._cancel_event.is_set():
                self._abort("cancelled")
            elif time.monotonic() >= self._deadline:
                self._abort("timeout")

    def stop(self) -> str | None:
        """Stop the watcher and synchronously catch a just-fired deadline."""
        # Join the polling loop before the final check so cancellation/deadline
        # signals raised during shutdown are still observed by the caller.
        self._stop_event.set()
        if self._thread.is_alive():
            self._thread.join(timeout=1.0)
        if self._cancel_event is not None and self._cancel_event.is_set():
            self._abort("cancelled")
        elif time.monotonic() >= self._deadline:
            self._abort("timeout")
        return self.reason


def run_ffmpeg_convert_with_cancel(
    run_download,
    *,
    output_path,
    cancel_event: threading.Event | None,
    timeout_seconds: float,
    started_at: float,
):
    """Run yt-dlp's normal postprocessor chain with a bounded FFmpeg watchdog."""
    watchdog = _FFmpegProcessWatchdog(
        output_path,
        cancel_event=cancel_event,
        timeout_seconds=timeout_seconds,
        started_at=started_at,
    )
    watchdog.start()
    try:
        result = run_download()
    except BaseException:
        reason = watchdog.stop()
        if reason == "cancelled":
            raise FFmpegWatchdogCancelled from None
        if reason == "timeout":
            raise FFmpegWatchdogTimeout from None
        raise
    reason = watchdog.stop()
    if reason == "cancelled":
        raise FFmpegWatchdogCancelled
    if reason == "timeout":
        raise FFmpegWatchdogTimeout
    return result


def provider_circuit_open_outcome(provider: str, operation: str):
    """Build a typed domain failure for a provider operation in OPEN state."""
    from music.domain.results.provider_outcome import (
        ProviderOutcome as DomainProviderOutcome,
        ProviderStatus as DomainProviderStatus,
    )

    breaker = _provider_circuit_breaker(provider, operation)
    return DomainProviderOutcome.failure(
        provider,
        DomainProviderStatus.RATE_LIMITED,
        error_type="CircuitBreakerOpen",
        retryable=True,
        retry_after_seconds=breaker.retry_after_seconds,
    )
