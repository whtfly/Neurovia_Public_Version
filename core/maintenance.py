"""Хранит режим обслуживания и lifecycle worker-ы фонового обслуживания."""

import logging
import math
import threading
from collections.abc import Callable
from datetime import datetime, timezone
from threading import RLock

logger = logging.getLogger(__name__)

_lock = RLock()
_enabled = False
_started_at = None


def set_maintenance_mode(enabled: bool) -> dict:
    """Включает или отключает режим обслуживания и возвращает обновлённое состояние."""
    global _enabled, _started_at
    with _lock:
        enabled = bool(enabled)
        if enabled and not _enabled:
            _started_at = datetime.now(timezone.utc).isoformat()
        elif not enabled:
            _started_at = None
        _enabled = enabled
        return {"enabled": _enabled, "started_at": _started_at}


def get_maintenance_state() -> dict:
    """Возвращает текущее состояние режима обслуживания."""
    with _lock:
        return {"enabled": _enabled, "started_at": _started_at}


class PeriodicMaintenanceWorker:
    """Runs one maintenance callback periodically under application lifecycle control."""

    def __init__(
        self,
        callback: Callable[[], bool | None],
        *,
        interval_seconds: float = 15 * 60,
        name: str = "periodic-maintenance",
    ) -> None:
        if not callable(callback):
            raise TypeError("callback must be callable")
        if (
            not isinstance(interval_seconds, (int, float))
            or isinstance(interval_seconds, bool)
        ):
            raise ValueError("interval_seconds must be a finite positive number")
        try:
            interval = float(interval_seconds)
        except (OverflowError, ValueError) as exc:
            raise ValueError(
                "interval_seconds must be a finite positive number"
            ) from exc
        if (
            not math.isfinite(interval)
            or interval <= 0
            or interval > threading.TIMEOUT_MAX
        ):
            raise ValueError("interval_seconds must be a finite positive number")
        if not isinstance(name, str) or not name.strip():
            raise ValueError("name must not be empty")

        self._callback = callback
        self._interval_seconds = interval
        self._name = name
        self._stop_event = threading.Event()
        self._lock = threading.Lock()
        self._thread: threading.Thread | None = None
        self._stopping = False
        self._stop_joining = False

    def start(self) -> bool:
        """Start the single worker; return False when it is already running."""
        with self._lock:
            if self._stopping or (
                self._thread is not None and self._thread.is_alive()
            ):
                return False
            self._stop_event.clear()
            thread = threading.Thread(
                target=self._run,
                name=self._name,
                daemon=True,
            )
            self._thread = thread
            try:
                thread.start()
            except Exception:
                self._thread = None
                raise
            return True

    def stop(self, timeout: float = 5.0) -> bool:
        """Stop the worker and report whether its callback finished before timeout."""
        if (
            not isinstance(timeout, (int, float))
            or isinstance(timeout, bool)
        ):
            raise ValueError("timeout must be a finite non-negative number")
        try:
            timeout = float(timeout)
        except (OverflowError, ValueError) as exc:
            raise ValueError(
                "timeout must be a finite non-negative number"
            ) from exc
        if (
            not math.isfinite(timeout)
            or timeout < 0
            or timeout > threading.TIMEOUT_MAX
        ):
            raise ValueError("timeout must be a finite non-negative number")
        with self._lock:
            thread = self._thread
            if thread is None:
                return not self._stopping
            self._stop_event.set()
            self._stopping = True
            if thread is threading.current_thread():
                return False
            self._stop_joining = True
        try:
            thread.join(timeout)
        finally:
            with self._lock:
                self._stop_joining = False
                stopped = not thread.is_alive()
                if stopped:
                    if self._thread is thread:
                        self._thread = None
                    self._stopping = False
        return stopped

    def _run(self) -> None:
        try:
            while not self._stop_event.wait(self._interval_seconds):
                try:
                    self._callback()
                except Exception:
                    logger.exception(
                        "maintenance.worker_failed | worker=%s",
                        self._name,
                    )
        finally:
            with self._lock:
                if self._thread is threading.current_thread():
                    self._thread = None
                    if not self._stop_joining:
                        self._stopping = False
