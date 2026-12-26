"""Music session cancellation and worker shutdown coordination."""

from __future__ import annotations

import logging

from music.presentation.telegram.session_store import SessionStore


class MusicCancellationWorkflow:
    """Invalidate scoped sessions and coordinate cancellation with worker owners."""

    def __init__(
        self,
        *,
        sessions: dict,
        sessions_lock,
        session_store=None,
        music_pending,
        music_task_queue,
        music_worker_manager,
        session_key,
        delete_session_messages,
        delete_music_screen,
        release_unowned_session_guard,
        logger: logging.Logger,
    ) -> None:
        self._sessions = sessions
        self._sessions_lock = sessions_lock
        if session_store is None:
            session_store = SessionStore(
                session_key=session_key,
                anonymous_key_offset=0,
            )
            session_store.sessions = sessions
            session_store.lock = sessions_lock
            session_store.storage_key = lambda chat_id, session: session_key(
                chat_id,
                session.owner_id or 0,
            )
        self._session_store = session_store
        self._music_pending = music_pending
        self._music_task_queue = music_task_queue
        self._music_worker_manager = music_worker_manager
        self._session_key = session_key
        self._delete_session_messages = delete_session_messages
        self._delete_music_screen = delete_music_screen
        self._release_unowned_session_guard = release_unowned_session_guard
        self._logger = logger

    def _clear_music_modes_for_chat(self, chat_id: int) -> None:
        """Clear ModeManager and legacy mapping implementations."""
        pop_chat = getattr(self._music_pending, "pop_chat", None)
        if callable(pop_chat):
            pop_chat(chat_id)
            return

        try:
            keys = tuple(self._music_pending)
        except TypeError:
            return

        for key in keys:
            belongs_to_chat = key == chat_id or (
                isinstance(key, tuple) and bool(key) and key[0] == chat_id
            )
            if belongs_to_chat:
                self._music_pending.pop(key, None)

    def begin_shutdown(self) -> None:
        """Reject new work, stop dispatch, and cancel every active session."""
        self._music_worker_manager.mark_shutdown()
        self._music_task_queue.begin_shutdown()
        self.cancel(chat_id=None, shutdown=False, cancel_completed=True)

    def wait_for_shutdown(self, timeout: float = 5.0) -> bool:
        """Wait for music workers after begin_shutdown has been called."""
        return self._music_task_queue.wait_for_shutdown(timeout)

    def cancel(
        self,
        chat_id: int | None = None,
        *,
        actor_id: int | None = None,
        shutdown: bool = False,
        wait_timeout: float = 5.0,
        clear_awaiting_clue: bool = False,
        cancel_completed: bool = False,
    ) -> bool | None:
        """Cancel active sessions and optionally wait for queue shutdown.

        Completed result sessions remain available to their Telegram callbacks
        during ordinary user cancellation. Shutdown explicitly opts into
        invalidating every session.
        """
        if clear_awaiting_clue:
            if (
                chat_id is None
                or not isinstance(actor_id, int)
                or isinstance(actor_id, bool)
                or actor_id <= 0
            ):
                return False
            with self._sessions_lock:
                session = self._session_store.get_current(
                    chat_id,
                    actor_id=actor_id,
                )
                if (
                    session is not None
                    and session.phase == "awaiting_clue"
                    and self._session_store.transition(
                        chat_id,
                        session,
                        "awaiting_clue",
                        "completed",
                    )
                    is not None
                ):
                    session.awaiting_clue_expires_at = None
                    self._logger.info(
                        "[MUSIC][SESSION][CLUE_WINDOW_CLEARED] trace_id=%s chat=%s user=%s search=%s reason=system_action",
                        session.trace_id,
                        chat_id,
                        actor_id,
                        session.session_id,
                    )
            return False

        if shutdown:
            self._music_worker_manager.mark_shutdown()

        with self._sessions_lock:
            if chat_id is None:
                candidates = list(self._sessions.items())
                self._music_pending.clear()
            elif actor_id is None:
                candidates = [
                    (key, session)
                    for key, session in self._sessions.items()
                    if key[0] == chat_id
                ]
                self._clear_music_modes_for_chat(chat_id)
            elif (
                isinstance(actor_id, int)
                and not isinstance(actor_id, bool)
                and actor_id > 0
            ):
                key = self._session_key(chat_id, actor_id)
                session = self._sessions.get(key)
                candidates = [(key, session)] if session is not None else []
                self._music_pending.pop(key, None)
            else:
                candidates = [
                    (key, session)
                    for key, session in self._sessions.items()
                    if key[0] == chat_id
                    and not (
                        isinstance(session.owner_id, int)
                        and not isinstance(session.owner_id, bool)
                        and session.owner_id > 0
                    )
                ]
                self._music_pending.pop(self._session_key(chat_id, 0), None)

            affected_items = [
                (key, session)
                for key, session in candidates
                if (cancel_completed or shutdown or session.phase != "completed")
                and self._session_store.cancel_if_current(key[0], session)
            ]
            upload_may_complete = any(
                session.upload_in_progress for _key, session in affected_items
            )

        affected = []
        for key, session in affected_items:
            self._music_task_queue.cancel_session(session)
            # An upload already in progress is not interruptible; its worker
            # remains responsible for the final delivery and cleanup.
            self._delete_session_messages(key[0], session, full_ui=not shutdown)
            self._release_unowned_session_guard(session)
            affected.append(session)

        if chat_id is not None:
            self._delete_music_screen(
                chat_id,
                actor_id=actor_id,
                preserve_active_session=True,
                preserve_lyrics_page_markup=True,
            )
        else:
            for affected_chat_id in dict.fromkeys(
                key[0] for key, _session in affected_items
            ):
                self._delete_music_screen(
                    affected_chat_id,
                    preserve_active_session=True,
                    preserve_lyrics_page_markup=True,
                )

        if affected:
            self._logger.info(
                "Отменены активные музыкальные операции. Область: %s, задач: %s.",
                chat_id if actor_id is None else f"{chat_id}/{actor_id}",
                len(affected),
            )

        shutdown_complete = None
        if shutdown:
            if wait_timeout == 0:
                self._music_task_queue.begin_shutdown()
                shutdown_complete = None
            else:
                self._music_task_queue.begin_shutdown()
                shutdown_complete = self._music_task_queue.wait_for_shutdown(
                    wait_timeout
                )
            if shutdown_complete is False:
                self._logger.warning(
                    "После ожидания завершения осталось музыкальных задач: %s.",
                    getattr(self._music_task_queue, "active_count", 0),
                )
            else:
                self._logger.info("Все фоновые музыкальные задачи завершены.")

        return shutdown_complete if shutdown else upload_may_complete
