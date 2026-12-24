"""Управляет запуском, Telegram polling и штатным завершением приложения."""

import inspect
import logging
import threading

from telebot import TeleBot
from groq import Groq

from core.bot import configure_bot_commands
from core.bot_status import BotStatusSync
from core.lifecycle_client import LifecycleClient
from core.maintenance import set_maintenance_mode
from core.task_supervisor import TaskSupervisor
from core.telegram_identity import initialize_bot_identity
from core.telegram_connection import (
    _TelegramPollingConnectionMonitor as _TelegramPollingConnectionMonitor,
    _TelegramPollingNetworkError as _TelegramPollingNetworkError,
    sanitize_telegram_error,
)


logger = logging.getLogger(__name__)
console_logger = logging.getLogger("neurovia.console")

# Telegram может сохранять ранее заданный фильтр allowed_updates.
# Запрашиваем все типы обновлений, которые обрабатывают зарегистрированные хендлеры.
POLLING_ALLOWED_UPDATES = ["message", "callback_query", "my_chat_member"]
# Учитываем 180-секундный лимит yt-dlp и время на постобработку и отправку файла.
MUSIC_WORKER_SHUTDOWN_TIMEOUT_SECONDS = 210.0
# Leaves a bounded tail for provider/AI futures after the music queue has drained.
BACKGROUND_TASK_SHUTDOWN_TIMEOUT_SECONDS = 240.0
class Application:
    """Главный объект Telegram-приложения Neurovia."""

    def __init__(
        self,
        bot: TeleBot,
        groq_client: Groq,
        music_service,
        cancel_music_search=None,
        lifecycle_credentials=None,
        ai_service=None,
        sqlite_maintenance=None,
        daily_report_service=None,
        maintenance_worker=None,
        task_supervisor: TaskSupervisor | None = None,
        quota_alert_supervisor: TaskSupervisor | None = None,
        quota_alert_executor=None,
        on_quota_alert_shutdown=None,
        bot_status_sync: BotStatusSync | None = None,
    ):
        self.bot = bot
        self.groq_client = groq_client
        self.music_service = music_service
        self.ai_service = ai_service
        self.sqlite_maintenance = sqlite_maintenance
        self.daily_report_service = daily_report_service
        self.maintenance_worker = maintenance_worker
        self.task_supervisor = task_supervisor or TaskSupervisor()
        self.quota_alert_supervisor = quota_alert_supervisor
        self.quota_alert_executor = quota_alert_executor
        self.on_quota_alert_shutdown = on_quota_alert_shutdown
        self.cancel_music_search = cancel_music_search
        self.bot_status_sync = bot_status_sync
        self._telegram_identity_ready = False
        self._status_lock = threading.RLock()

        self._shutdown_event = threading.Event()
        self._shutdown_reason = None
        self._maintenance_state = set_maintenance_mode(False)
        self._lifecycle_credentials = lifecycle_credentials
        self._lifecycle_client = LifecycleClient(
            shutdown_callback=lambda: self.request_shutdown("Control Manager"),
            maintenance_callback=self.set_maintenance,
        )

    def set_maintenance(self, enabled: bool) -> None:
        """Приостанавливает пользовательские обработчики, не отключая бота и контроллер."""
        with self._status_lock:
            self._maintenance_state = set_maintenance_mode(enabled)
            if self.bot_status_sync is not None and self._telegram_identity_ready:
                self.bot_status_sync.sync("maintenance" if enabled else "online")
        if enabled and self.cancel_music_search is not None:
            try:
                self.cancel_music_search(None, wait_timeout=5.0)
            except Exception:
                logger.exception(
                    "Не удалось отменить активные музыкальные операции при включении техработ."
                )
        console_logger.warning(
            "Режим технических работ %s.",
            "включён" if enabled else "выключен",
        )

    def request_shutdown(self, reason: str = "application request") -> None:
        """Запрашивает штатное завершение по команде контроллера или локальному сигналу."""
        if not self._shutdown_event.is_set():
            self._shutdown_reason = reason
            logger.warning(
                "Graceful application shutdown requested | source=%s",
                reason,
            )
        self._shutdown_event.set()
        try:
            self.bot.stop_polling()
        except Exception:
            logger.exception("Не удалось отправить Telegram polling сигнал остановки.")

    @staticmethod
    def _shutdown_component(title: str, callback):
        """Выполняет этап остановки, не прерывая последующие действия очистки."""
        console_logger.info("Остановка: %s — начато.", title)
        try:
            result = callback()
        except Exception:
            logger.exception("Не удалось завершить компонент: %s.", title)
            console_logger.error("Остановка: %s — завершилась с ошибкой.", title)
            return False
        else:
            if result is False:
                console_logger.error("Остановка: %s — не подтверждена.", title)
            else:
                console_logger.info("Остановка: %s — успешно.", title)
            return result

    def _startup_cancelled(self) -> bool:
        """Проверяет, была ли запрошена остановка приложения во время запуска."""
        if not self._shutdown_event.is_set():
            return False
        logger.info("Startup cancelled because application shutdown was requested.")
        return True

    def start(self) -> None:
        """Запускает Telegram polling и повторяет попытки после временных ошибок API."""
        logger.info("Запуск Telegram polling...")
        startup_announced = False
        commands_registered = False
        lifecycle_credentials = self._lifecycle_credentials
        self._lifecycle_credentials = None
        polling_monitor = None
        pending_updates_skipped = False

        try:
            # Workers are part of the protected startup lifecycle: if a later
            # component fails to start, already-started workers are stopped in finally.
            if self.maintenance_worker is not None:
                self.maintenance_worker.start()
            if self.daily_report_service is not None:
                self.daily_report_service.start()

            self._lifecycle_client.start(credentials=lifecycle_credentials)
            if self._startup_cancelled():
                return

            polling_monitor = _TelegramPollingConnectionMonitor(self.bot)
            polling_monitor.install()

            while not self._shutdown_event.is_set():
                try:
                    if not startup_announced:
                        bot_identity = initialize_bot_identity(self.bot)
                        with self._status_lock:
                            self._telegram_identity_ready = True
                            if self.bot_status_sync is not None:
                                self.bot_status_sync.sync(
                                    "maintenance"
                                    if self._maintenance_state.get("enabled")
                                    else "online"
                                )
                        if self._startup_cancelled():
                            break
                        if not commands_registered:
                            configure_bot_commands(self.bot)
                            commands_registered = True
                        if self._startup_cancelled():
                            break

                        bot_username = (
                            f"@{bot_identity.username}"
                            if bot_identity.username
                            else f"ID {bot_identity.bot_id}"
                        )
                        console_logger.info(
                            "Telegram API доступен. Бот: %s.",
                            bot_username,
                        )
                        startup_announced = True

                    if self._startup_cancelled():
                        break
                    if not pending_updates_skipped:
                        # Mirror pyTelegramBotAPI's pending-update reset through
                        # its public API. Mark it complete only after Telegram
                        # confirms the offset, never before a possibly failing call.
                        self.bot.get_updates(offset=-1, timeout=0)
                        pending_updates_skipped = True

                    if polling_monitor is not None:
                        polling_monitor.mark_polling_started()
                    console_logger.info("Long polling запускается.")
                    self.bot.infinity_polling(
                        skip_pending=False,
                        timeout=10,
                        long_polling_timeout=5,
                        allowed_updates=list(POLLING_ALLOWED_UPDATES),
                    )

                except KeyboardInterrupt:
                    console_logger.info(
                        "Получен Ctrl+C. Выполняется штатное завершение Neurovia."
                    )
                    self.request_shutdown("KeyboardInterrupt")
                    break

                except Exception as error:
                    if self._shutdown_event.is_set():
                        break
                    logger.error(
                        "Ошибка Telegram polling: %s", sanitize_telegram_error(error)
                    )
                    self._shutdown_event.wait(5)

                else:
                    if self._shutdown_event.is_set():
                        break
                    logger.warning(
                        "Polling неожиданно завершился. Повторный запуск через 5 секунд."
                    )
                    self._shutdown_event.wait(5)

        finally:
            # One deadline covers executor futures across MusicService and AIService.
            # The services keep ownership of their executors and provider limits.
            self.task_supervisor.begin_shutdown(
                BACKGROUND_TASK_SHUTDOWN_TIMEOUT_SECONDS
            )
            quota_alert_workers_stopped = True
            if self.on_quota_alert_shutdown is not None:
                self._shutdown_component(
                    "Groq quota alert callback",
                    self.on_quota_alert_shutdown,
                )
            if self.quota_alert_supervisor is not None:
                self.quota_alert_supervisor.begin_shutdown(2.0)
                quota_alert_workers_stopped = (
                    self._shutdown_component(
                        "Groq quota alert delivery",
                        lambda: self.quota_alert_supervisor.wait_for_shutdown(),
                    )
                    is not False
                )
                if self.quota_alert_executor is not None:
                    executor_result = self._shutdown_component(
                        "Groq quota alert executor",
                        lambda: self.quota_alert_executor.shutdown(
                            wait=False,
                            cancel_futures=True,
                        ),
                    )
                    quota_alert_workers_stopped = (
                        quota_alert_workers_stopped and executor_result is not False
                    )
            if not quota_alert_workers_stopped:
                logger.warning(
                    "Groq quota alert worker exceeded shutdown deadline; "
                    "continuing independent application shutdown."
                )
            maintenance_worker_stopped = True
            if self.maintenance_worker is not None:
                result = self._shutdown_component(
                    "Periodic maintenance worker",
                    self.maintenance_worker.stop,
                )
                maintenance_worker_stopped = result is not False

            report_workers_stopped = True
            if self.daily_report_service is not None:
                result = self._shutdown_component(
                    "Daily report worker",
                    lambda: self.daily_report_service.stop(
                        timeout=min(8.0, self.task_supervisor.remaining)
                    ),
                )
                report_workers_stopped = result is not False and report_workers_stopped
            if polling_monitor is not None:
                polling_monitor.close()
            self._shutdown_component("Lifecycle IPC", self._lifecycle_client.stop)
            with self._status_lock:
                if self.bot_status_sync is not None:
                    self.bot_status_sync.sync("offline")
            if self._shutdown_reason:
                logger.warning(
                    "Application shutdown path entered | source=%s",
                    self._shutdown_reason,
                )

            console_logger.info("Начато штатное завершение Neurovia.")

            begin_background_shutdown = (
                getattr(self.cancel_music_search, "begin_shutdown", None)
                if inspect.getattr_static(
                    self.cancel_music_search, "begin_shutdown", None
                )
                is not None
                else None
            )
            if callable(begin_background_shutdown):
                self._shutdown_component(
                    "Background worker shutdown signal",
                    begin_background_shutdown,
                )

            stop_bot = getattr(self.bot, "stop_bot", None)
            if (
                callable(stop_bot)
                and report_workers_stopped
            ):
                telegram_shutdown_result = self._shutdown_component(
                    "Telegram bot and worker pool",
                    stop_bot,
                )
            else:
                # A report worker may still be using the bot's HTTP client.
                # Stop polling, but keep the bot and dependent resources open.
                telegram_shutdown_result = self._shutdown_component(
                    "Telegram polling",
                    self.bot.stop_polling,
                )
            # Quota-alert delivery is an independent background subsystem.
            # If it misses its own shutdown deadline, keep the Telegram transport
            # available for that worker, but do not retain AI/music dependencies
            # that it does not own.
            telegram_workers_stopped = (
                telegram_shutdown_result is not False and report_workers_stopped
            )

            music_workers_stopped = True
            wait_background_shutdown = (
                getattr(self.cancel_music_search, "wait_for_shutdown", None)
                if inspect.getattr_static(
                    self.cancel_music_search, "wait_for_shutdown", None
                )
                is not None
                else None
            )
            if callable(wait_background_shutdown):
                shutdown_result = self._shutdown_component(
                    "Музыкальные задачи и Top-10 workers",
                    lambda: wait_background_shutdown(
                        min(
                            MUSIC_WORKER_SHUTDOWN_TIMEOUT_SECONDS,
                            self.task_supervisor.remaining,
                        )
                    ),
                )
                music_workers_stopped = shutdown_result is not False
            elif self.cancel_music_search is not None:
                shutdown_result = self._shutdown_component(
                    "Музыкальные задачи и Top-10 workers",
                    lambda: self.cancel_music_search(
                        shutdown=True,
                        wait_timeout=min(
                            MUSIC_WORKER_SHUTDOWN_TIMEOUT_SECONDS,
                            self.task_supervisor.remaining,
                        ),
                    ),
                )
                music_workers_stopped = shutdown_result is not False

            supervisor_result = self._shutdown_component(
                "Background task supervisor",
                self.task_supervisor.wait_for_shutdown,
            )
            music_workers_stopped = (
                music_workers_stopped and supervisor_result is not False
            )

            if not telegram_workers_stopped or not music_workers_stopped:
                logger.critical(
                    "Telegram, report, or background music workers did not stop cleanly; "
                    "dependent services and clients will remain open to avoid use-after-close."
                )
                console_logger.error(
                    "Остановка зависимостей отложена: фоновые отчёты или музыкальные задачи ещё работают."
                )
            dependencies_stopped = (
                telegram_workers_stopped
                and music_workers_stopped
                and report_workers_stopped
                and maintenance_worker_stopped
            )

            if dependencies_stopped and self.ai_service is not None:
                ai_shutdown_result = self._shutdown_component(
                    "AIService history compaction",
                    self.ai_service.shutdown,
                )
                dependencies_stopped = ai_shutdown_result is not False

            if dependencies_stopped:
                music_shutdown_result = self._shutdown_component(
                    "MusicService",
                    self.music_service.shutdown,
                )
                dependencies_stopped = music_shutdown_result is not False

            if dependencies_stopped:
                close_client = getattr(self.groq_client, "close", None)
                if callable(close_client):
                    groq_shutdown_result = self._shutdown_component(
                        "Клиент Groq",
                        close_client,
                    )
                    dependencies_stopped = groq_shutdown_result is not False
                else:
                    console_logger.info(
                        "Закрытие клиента Groq пропущено: метод close() отсутствует."
                    )

            if dependencies_stopped and self.sqlite_maintenance is not None:
                maintenance_result = self._shutdown_component(
                    "SQLite maintenance",
                    self.sqlite_maintenance,
                )
                if maintenance_result is False:
                    logger.error(
                        "SQLite maintenance завершилось не полностью; "
                        "данные сохранены, обслуживание WAL будет повторено при следующем запуске."
                    )

            if dependencies_stopped:
                console_logger.info("Neurovia остановлена.")
            else:
                logger.critical(
                    "Graceful shutdown не подтверждён; зависимые сервисы и SQLite maintenance "
                    "оставлены незавершёнными во избежание use-after-close."
                )
                console_logger.warning(
                    "Завершение Neurovia не подтверждено: один или несколько workers/services ещё работают."
                )
