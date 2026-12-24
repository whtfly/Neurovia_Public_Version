"""Отслеживает состояние сетевого соединения Telegram long polling."""

import logging
import re
from collections import OrderedDict
from dataclasses import dataclass

import requests

from core.privacy import sanitize_sensitive_text


logger = logging.getLogger("neurovia.telegram_connection")


class _TelegramPollingNetworkError(Exception):
    """Обозначает сетевую ошибку, уже зарегистрированную монитором соединения."""

    def __init__(self, original_error: Exception):
        self.original_error = original_error
        super().__init__(
            f"[neurovia-network-retry] "
            f"{type(original_error).__name__}: {original_error}"
        )


class _TelegramPollingNetworkLogFilter(logging.Filter):
    """Подавляет только повторные логи TeleBot о сетевых сбоях монитора."""

    def filter(self, record: logging.LogRecord) -> bool:
        if record.name != "TeleBot":
            return True
        try:
            message = record.getMessage()
        except Exception:
            return True
        return not message.startswith(
            "Infinity polling exception: [neurovia-network-retry]"
        )


def _find_network_error(error: Exception) -> Exception | None:
    """Находит транспортную ошибку, вложенную в ApiException библиотеки pyTelegramBotAPI."""
    pending = [error]
    visited = set()

    while pending:
        current = pending.pop()
        if id(current) in visited:
            continue
        visited.add(id(current))

        if isinstance(
            current, (requests.exceptions.RequestException, OSError, TimeoutError)
        ):
            return current

        for attribute in (
            "__cause__",
            "__context__",
            "original_error",
            "error",
            "result",
        ):
            nested = getattr(current, attribute, None)
            if isinstance(nested, BaseException):
                pending.append(nested)

    return None


def sanitize_telegram_error(error: BaseException | str) -> str:
    """Return a Telegram error description without credentials or volatile addresses."""
    text = str(error)
    # Some test doubles and third-party wrappers use non-standard token lengths.
    text = re.sub(r"(?i)(/bot)[^/\s?#]+", r"\1***:REDACTED", text)
    text = sanitize_sensitive_text(text)
    return re.sub(r"0x[0-9a-fA-F]+", "0x<address>", text)


@dataclass(frozen=True, slots=True)
class FailureEvent:
    """Immutable description of one retry failure."""

    is_first_failure: bool
    is_new_signature: bool
    is_reminder: bool
    failures: int
    error_type: str
    safe_message: str


class TelegramRetryTracker:
    """Track distinct Telegram retry failures with bounded FIFO memory."""

    def __init__(
        self,
        *,
        logger_instance: logging.Logger | None = None,
        reminder_interval: int = 12,
        max_remembered_errors: int = 32,
    ) -> None:
        if reminder_interval <= 0:
            raise ValueError("reminder_interval must be greater than zero")
        if max_remembered_errors <= 0:
            raise ValueError("max_remembered_errors must be greater than zero")
        self.logger = logger_instance or logger
        self.reminder_interval = reminder_interval
        self.max_remembered_errors = max_remembered_errors
        self.failures = 0
        self.seen_errors: OrderedDict[tuple[str, str], None] = OrderedDict()

    def record_failure(self, error: Exception) -> FailureEvent:
        """Record a failure and report whether it is new or a reminder boundary."""
        self.failures += 1
        error_type = type(error).__name__
        safe_message = sanitize_telegram_error(error)
        signature = (error_type, safe_message)
        is_new_signature = signature not in self.seen_errors
        if is_new_signature:
            self.seen_errors[signature] = None
            if len(self.seen_errors) > self.max_remembered_errors:
                self.seen_errors.popitem(last=False)
        return FailureEvent(
            is_first_failure=self.failures == 1,
            is_new_signature=is_new_signature,
            is_reminder=self.failures % self.reminder_interval == 0,
            failures=self.failures,
            error_type=error_type,
            safe_message=safe_message,
        )

    def record_recovery(self) -> int:
        """Return the outage length and reset all retry-signature state."""
        previous_failures = self.failures
        self.failures = 0
        self.seen_errors.clear()
        return previous_failures


class _TelegramPollingConnectionMonitor:
    """Отслеживает getUpdates этого бота, не создавая дополнительный poller."""

    _REMINDER_INTERVAL = 12
    _MAX_REMEMBERED_ERRORS = 32

    def __init__(self, bot):
        self.bot = bot
        self._original_get_updates = None
        self._telebot_logger = logging.getLogger("TeleBot")
        self._log_filter = _TelegramPollingNetworkLogFilter()
        self._connection_lost = False
        self._retry_tracker = TelegramRetryTracker(
            logger_instance=logger,
            reminder_interval=self._REMINDER_INTERVAL,
            max_remembered_errors=self._MAX_REMEMBERED_ERRORS,
        )
        self._polling_started = False
        self._polling_connected = False

    def install(self) -> bool:
        """Оборачивает get_updates конкретного экземпляра бота."""
        if self._original_get_updates is not None:
            return True

        original_get_updates = getattr(self.bot, "get_updates", None)
        if not callable(original_get_updates):
            return False

        self._original_get_updates = original_get_updates

        def monitored_get_updates(*args, **kwargs):
            try:
                updates = original_get_updates(*args, **kwargs)
            except Exception as error:
                network_error = _find_network_error(error)
                if network_error is None:
                    raise
                self._record_failure(network_error)
                # Преобразуем ApiException библиотеки pyTelegramBotAPI в обычное исключение,
                # чтобы её ветка повторных попыток не скрыла сбой до регистрации
                # потери соединения монитором.
                raise _TelegramPollingNetworkError(network_error) from error
            self._record_success()
            return updates

        self.bot.get_updates = monitored_get_updates
        self._telebot_logger.addFilter(self._log_filter)
        return True

    def mark_polling_started(self) -> None:
        """Разрешает readiness-событие только после начала штатного long polling."""
        self._polling_started = True

    def close(self) -> None:
        """Восстанавливает метод бота и удаляет временный фильтр логов."""
        if self._original_get_updates is None:
            return
        self.bot.get_updates = self._original_get_updates
        self._original_get_updates = None
        self._telebot_logger.removeFilter(self._log_filter)

    @property
    def _failure_count(self) -> int:
        """Compatibility view of the shared retry tracker counter."""
        return self._retry_tracker.failures

    @property
    def _seen_errors(self):
        """Compatibility view of the shared bounded signature cache."""
        return self._retry_tracker.seen_errors

    def _record_failure(self, error: Exception) -> None:
        event = self._retry_tracker.record_failure(error)
        self._connection_lost = True
        if event.is_first_failure:
            logger.error(
                "Telegram connection lost. Polling will retry. Error: %s",
                event.safe_message,
            )
        elif event.is_new_signature:
            logger.warning(
                "Telegram polling retry failed with a different network error: %s",
                event.safe_message,
            )
        if event.is_reminder:
            logger.warning(
                "Telegram connection is still unavailable. Retry attempts: %s",
                event.failures,
            )

    def _record_success(self) -> None:
        if not self._polling_started:
            return

        if not self._polling_connected:
            logger.info("telegram.polling.connected | get_updates_succeeded=true")
            self._polling_connected = True

        if not self._connection_lost:
            return

        logger.info("Telegram connection restored. Polling resumed.")
        self._connection_lost = False
        self._retry_tracker.record_recovery()
