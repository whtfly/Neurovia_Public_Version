"""Lifecycle and queue coordination for Telegram music background workers."""

from __future__ import annotations

import threading
from collections.abc import Callable


class MusicWorkerManager:
    """Owns music queue admission, worker ownership and shutdown state."""

    def __init__(
        self,
        bot,
        task_queue,
        sessions_lock,
        bind_session_context: Callable,
        *,
        anonymous_session_key_offset: int,
        logger,
    ) -> None:
        self.bot = bot
        self.task_queue = task_queue
        self.sessions_lock = sessions_lock
        self.bind_session_context = bind_session_context
        self.anonymous_session_key_offset = anonymous_session_key_offset
        self.logger = logger
        self._lock = threading.Lock()
        self._shutdown = False

    def clear_session_guard(self, session) -> None:
        """Clear the session-local guard identity after admission is complete."""
        session.guard_user_id = None
        session.guard_owner = None

    def release_unowned_session_guard(self, session) -> None:
        """Clear local guard identity only when no background worker owns it."""
        with self.sessions_lock:
            if session.guard_owner is None:
                self.clear_session_guard(session)

    def is_shutdown(self) -> bool:
        """Return whether this manager has stopped accepting new workers."""
        with self._lock:
            return self._shutdown

    def mark_shutdown(self) -> None:
        """Reject future worker submissions before queue shutdown begins."""
        with self._lock:
            self._shutdown = True

    def start(
        self,
        target,
        *,
        name: str,
        chat_id: int,
        session,
        on_start_failure: Callable[[], None] | None = None,
    ) -> bool:
        """Submit a session worker while preserving ownership and queue limits."""
        guard_id = session.guard_user_id
        if guard_id is None:
            guard_id = (
                session.owner_id
                if isinstance(session.owner_id, int) and session.owner_id > 0
                else abs(chat_id)
            )

        worker_started = False

        def on_start() -> None:
            """Transfer the session's guard ownership to the worker."""
            nonlocal worker_started
            with self.sessions_lock:
                session.guard_user_id = guard_id
                session.guard_owner = name
                worker_started = True

        def on_finish() -> None:
            """Release worker ownership or recover a rejected worker startup."""
            notify_start_failure = False
            recover_start_failure = False
            with self.sessions_lock:
                if session.guard_owner == name:
                    session.guard_owner = None
                elif not worker_started and not session.cancel_event.is_set():
                    if on_start_failure is None:
                        session.phase = "completed"
                        notify_start_failure = True
                    else:
                        recover_start_failure = True
            if not worker_started:
                self.release_unowned_session_guard(session)
            if recover_start_failure and not session.cancel_event.is_set():
                try:
                    on_start_failure()
                except Exception:
                    self.logger.exception(
                        "Не удалось восстановить музыкальную сессию после "
                        "отказа запуска worker."
                    )
                    notify_start_failure = True
            if notify_start_failure and not session.cancel_event.is_set():
                try:
                    self.bot.send_message(
                        chat_id,
                        "Не удалось запустить музыкальную задачу. Попробуй ещё раз.",
                    )
                except Exception:
                    self.logger.warning(
                        "Не удалось отправить уведомление об ошибке запуска "
                        "музыкального worker.",
                        exc_info=True,
                    )

        if self.is_shutdown():
            self.release_unowned_session_guard(session)
            self._notify_user(
                chat_id,
                "Музыкальный поиск сейчас завершает работу. Попробуй позже.",
                reason="shutdown",
            )
            return False

        try:
            self.bind_session_context(chat_id, session)
        except Exception:
            self.release_unowned_session_guard(session)
            self.logger.exception(
                "Не удалось привязать контекст музыкальной worker-задачи."
            )
            self._notify_user(
                chat_id,
                "Не удалось запустить музыкальный поиск. Попробуй ещё раз.",
                reason="context_binding_error",
            )
            return False
        queue_owner_id = guard_id
        if not (
            isinstance(session.owner_id, int)
            and not isinstance(session.owner_id, bool)
            and session.owner_id > 0
        ):
            # Anonymous Telegram updates have no stable sender ID. Keep their
            # queue identity session-scoped instead of sharing abs(chat_id).
            queue_owner_id = self.anonymous_session_key_offset + session.session_id
        try:
            accepted, reason, queue_position = self.task_queue.submit(
                queue_owner_id,
                session,
                target,
                name=name,
                on_start=on_start,
                on_finish=on_finish,
            )
        except Exception:
            self.release_unowned_session_guard(session)
            self.logger.exception("Не удалось поставить музыкальную задачу в очередь.")
            self._notify_user(
                chat_id,
                "Не удалось запустить музыкальный поиск. Попробуй ещё раз.",
                reason="queue_submit_error",
            )
            return False
        if not accepted:
            self.release_unowned_session_guard(session)
            if reason == "queue_full":
                self.logger.warning("Музыкальная очередь заполнена; запрос отклонён.")
                self._notify_user(
                    chat_id,
                    "Очередь музыкальных запросов заполнена. Попробуй повторить немного позже.",
                    reason="queue_full",
                )
            elif reason == "user_pending":
                self._notify_user(
                    chat_id,
                    "У тебя уже есть музыкальный запрос в очереди. Дождись его выполнения.",
                    reason="user_pending",
                )
            else:
                self.logger.error(
                    "Не удалось поставить музыкальную задачу в очередь: %s.",
                    reason,
                )
                self._notify_user(
                    chat_id,
                    "Не удалось запустить музыкальный поиск. Попробуй ещё раз.",
                    reason="queue_rejected",
                )
            return False

        if queue_position > 1:
            self.logger.info(
                "Музыкальная задача поставлена в очередь. Чат: %s, поиск: %s, позиция: %s.",
                chat_id,
                session.session_id,
                queue_position,
            )
            self._notify_user(
                chat_id,
                f"Запрос добавлен в очередь. Ожидающих задач: {queue_position}.",
                reason="queued",
            )
        return True

    def _notify_user(self, chat_id: int, message: str, *, reason: str) -> None:
        """Keep Telegram notification failures from corrupting worker admission."""
        try:
            self.bot.send_message(chat_id, message)
        except Exception:
            self.logger.warning(
                "Не удалось отправить уведомление о состоянии музыкальной очереди: %s.",
                reason,
                exc_info=True,
            )
