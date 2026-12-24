"""Best-effort synchronization of the main Telegram bot display name."""

from __future__ import annotations

import logging
import os
import threading
import time
from dataclasses import dataclass
from typing import Any

import requests

logger = logging.getLogger("neurovia.bot_status")


@dataclass(frozen=True)
class BotStatusSettings:
    """Validated display-name settings for the main Telegram bot."""

    enabled: bool = False
    base_name: str = "Neurovia AI"
    online_suffix: str = "🟢"
    maintenance_suffix: str = "🛠"
    offline_suffix: str = "🔴"
    timeout: tuple[float, float] = (1.5, 3.0)

    def display_name(self, status: str) -> str:
        """Build a Telegram-compatible display name for a known lifecycle state."""
        suffixes = {
            "online": self.online_suffix,
            "maintenance": self.maintenance_suffix,
            "offline": self.offline_suffix,
        }
        try:
            suffix = suffixes[status]
        except KeyError as exc:
            raise ValueError(f"Unknown bot status: {status}") from exc
        if not self.base_name.strip() or not suffix.strip():
            raise ValueError("Bot base name and status suffix must not be empty.")
        name = f"{self.base_name.strip()} {suffix.strip()}"
        if len(name) > 64:
            raise ValueError(
                f"Bot display name for status '{status}' must contain 1..64 characters."
            )
        return name


def _read_enabled(value: str | None) -> bool:
    normalized = (value or "false").strip().casefold()
    if normalized in {"1", "true", "yes", "on"}:
        return True
    if normalized in {"0", "false", "no", "off", ""}:
        return False
    raise ValueError("BOT_STATUS_SYNC_ENABLED must be a boolean value.")


def load_bot_status_settings(environ=None) -> BotStatusSettings:
    """Read and validate status-name settings without importing application config."""
    source = os.environ if environ is None else environ
    settings = BotStatusSettings(
        enabled=_read_enabled(source.get("BOT_STATUS_SYNC_ENABLED")),
        base_name=str(source.get("BOT_BASE_NAME", "Neurovia AI")).strip(),
        online_suffix=str(source.get("BOT_STATUS_NAME_ONLINE", "🟢")).strip(),
        maintenance_suffix=str(
            source.get("BOT_STATUS_NAME_MAINTENANCE", "🛠")
        ).strip(),
        offline_suffix=str(source.get("BOT_STATUS_NAME_OFFLINE", "🔴")).strip(),
    )
    if not settings.base_name:
        raise ValueError("BOT_BASE_NAME must not be empty.")
    for status in ("online", "maintenance", "offline"):
        settings.display_name(status)
    return settings


class BotStatusSync:
    """Rate-limited, best-effort Telegram setMyName client for one bot token."""

    def __init__(
        self,
        token: str | None,
        settings: BotStatusSettings,
        *,
        http=requests,
        clock=time.monotonic,
    ) -> None:
        self._token = (token or "").strip()
        self._settings = settings
        self._http = http
        self._clock = clock
        self._lock = threading.RLock()
        self._current_name: str | None = None
        self._retry_after_until = 0.0
        self._last_429_at: float | None = None

    @property
    def enabled(self) -> bool:
        """Return whether status synchronization has both opt-in and a token."""
        return self._settings.enabled and bool(self._token)

    def sync(self, status: str) -> bool:
        """Set the requested state; Telegram/network failures never escape."""
        if not self._settings.enabled:
            return False
        if not self._token:
            logger.warning("Bot display-name sync is enabled but TELEGRAM_TOKEN is unavailable.")
            return False
        try:
            target_name = self._settings.display_name(status)
        except ValueError:
            logger.warning("Bot display-name sync skipped: unknown or invalid status.")
            return False

        with self._lock:
            now = self._clock()
            if self._current_name == target_name:
                return True
            if now < self._retry_after_until:
                return False
            try:
                current_name = self._current_name
                if current_name is None:
                    payload = self._request("getMyName")
                    result = payload.get("result")
                    current_name = (
                        str(result.get("name", ""))
                        if isinstance(result, dict)
                        else ""
                    )
                    self._current_name = current_name
                if current_name == target_name:
                    return True
                payload = self._request("setMyName", {"name": target_name})
                if payload.get("ok") is not True:
                    logger.warning(
                        "Telegram rejected bot display-name update | status=%s",
                        status,
                    )
                    return False
                self._current_name = target_name
                self._last_429_at = None
                self._retry_after_until = 0.0
                logger.info("Main bot display name synchronized | status=%s", status)
                return True
            except Exception as exc:
                if self._retry_after_until <= self._clock():
                    self._retry_after_until = self._clock() + 5.0
                logger.warning(
                    "Could not synchronize main bot display name | status=%s error=%s",
                    status,
                    type(exc).__name__,
                )
                return False

    def _request(self, method: str, payload: dict[str, Any] | None = None) -> dict:
        response = self._http.post(
            f"https://api.telegram.org/bot{self._token}/{method}",
            json=payload or {},
            timeout=self._settings.timeout,
        )
        try:
            body = response.json()
        except (ValueError, requests.RequestException):
            body = {}
        status_code = getattr(response, "status_code", 200)
        if status_code == 429 or (
            isinstance(body, dict) and body.get("error_code") == 429
        ):
            parameters = body.get("parameters", {}) if isinstance(body, dict) else {}
            retry_after = parameters.get("retry_after", 60)
            try:
                delay = max(1.0, min(float(retry_after), 86400.0))
            except (TypeError, ValueError, OverflowError):
                delay = 60.0
            self._last_429_at = self._clock()
            self._retry_after_until = self._last_429_at + delay
            logger.warning(
                "Telegram bot display-name rate limit reached | retry_after=%.1fs",
                delay,
            )
            raise RuntimeError("Telegram setMyName rate limited")
        if status_code >= 400 or not isinstance(body, dict) or body.get("ok") is not True:
            raise RuntimeError("Telegram bot display-name API request failed")
        return body
