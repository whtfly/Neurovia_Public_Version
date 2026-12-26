"""Telegram user-input workflow for lyrics lookup."""

from __future__ import annotations

import logging
from collections.abc import Callable
from types import SimpleNamespace


class MusicLyricsInputWorkflow:
    """Handle menu-driven lyrics input."""

    def __init__(
        self,
        *,
        bot,
        music_pending,
        get_message_actor_id: Callable,
        session_key: Callable,
        log_lyrics_event: Callable,
        delete_music_screen: Callable,
        create_session: Callable,
        run_explicit_lyrics_search: Callable,
        log_incoming: Callable,
        user_logger: logging.Logger,
        max_input_chars: int,
    ) -> None:
        self._bot = bot
        self._music_pending = music_pending
        self._get_message_actor_id = get_message_actor_id
        self._session_key = session_key
        self._log_lyrics_event = log_lyrics_event
        self._delete_music_screen = delete_music_screen
        self._create_session = create_session
        self._run_explicit_lyrics_search = run_explicit_lyrics_search
        self._log_incoming = log_incoming
        self._user_logger = user_logger
        self._max_input_chars = max_input_chars

    def receive(self, message, *, expected_session_id: str | None = None) -> None:
        """Route text only to the captured active lyrics mode generation."""
        chat_id = message.chat.id
        actor_id = self._get_message_actor_id(message)
        if actor_id is None:
            return
        scope_key = self._session_key(chat_id, actor_id)
        supplied_text = (message.text or "").strip()
        peek_state = getattr(self._music_pending, "peek_state", None)
        if callable(peek_state):
            mode_state = peek_state(scope_key)
        else:
            # Keep compatibility with legacy dict-backed pending-mode stores.
            legacy_mode = self._music_pending.get(scope_key)
            mode_state = (
                SimpleNamespace(mode=legacy_mode, session_id=None)
                if isinstance(legacy_mode, str)
                else None
            )
        if (
            mode_state is None
            or mode_state.mode != "lyrics"
            or (
                expected_session_id is not None
                and mode_state.session_id != expected_session_id
            )
        ):
            # A system action or a newer mode may have replaced the captured mode.
            return
        if supplied_text.casefold() in {"назад", "отмена"}:
            self._user_logger.info(
                self._log_incoming(message, "отмена просмотра текста песни")
            )
            self._log_lyrics_event(
                chat_id,
                actor_id,
                "lyrics_request",
                "cancelled",
                reason="user_cancelled",
            )
            consume_state = getattr(self._music_pending, "consume_state", None)
            if callable(consume_state):
                claimed_state = consume_state(
                    scope_key, expected_session_id=mode_state.session_id
                )
            else:
                claimed_state = self._music_pending.pop(scope_key, None)
            if claimed_state is None:
                return
            self._delete_music_screen(chat_id, actor_id=actor_id)
            self._bot.send_message(chat_id, "Готово! Просмотр текста завершён.")
            return

        if not supplied_text or not any(
            character.isalnum() for character in supplied_text
        ):
            self._bot.send_message(
                chat_id,
                "Напиши название трека или имя исполнителя буквами (или нажми «Назад»)",
            )
            return
        if len(supplied_text) > self._max_input_chars:
            self._bot.send_message(
                chat_id,
                f"Запрос слишком большой. Максимум — {self._max_input_chars} символов.",
            )
            return

        consume_state = getattr(self._music_pending, "consume_state", None)
        if callable(consume_state):
            claimed_state = consume_state(
                scope_key, expected_session_id=mode_state.session_id
            )
        else:
            claimed_state = self._music_pending.pop(scope_key, None)
        if claimed_state is None:
            return
        self._user_logger.info(self._log_incoming(message, "запрос текста песни"))
        session = self._create_session(
            chat_id, [supplied_text], actor_id=actor_id, mode="lyrics"
        )
        self._log_lyrics_event(
            chat_id,
            actor_id,
            "lyrics_lookup",
            "started",
            session=session,
        )
        status_text = (
            "Ищу текст песни…\n"
            ""
        )
        with session.ui_lock:
            if session.cancel_event.is_set():
                return
            status = self._bot.send_message(chat_id, status_text)
            status_message_id = getattr(status, "message_id", None)
            session.status_message_id = status_message_id
            if isinstance(status_message_id, int):
                session.ui_message_ids.add(status_message_id)

        # Menu-driven lookup and explicit refinement share one provider workflow.
        self._run_explicit_lyrics_search(chat_id, session, supplied_text)
