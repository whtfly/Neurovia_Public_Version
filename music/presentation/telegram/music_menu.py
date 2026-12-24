"""Telegram entry workflow for the music menu."""

from __future__ import annotations

import logging
from collections.abc import Callable


class MusicMenuWorkflow:
    """Switch per-user input routing and display the music menu."""

    def __init__(
        self,
        *,
        bot,
        music_pending,
        session_key: Callable,
        cancel_music_search: Callable,
        cancel_popular_search: Callable | None,
        get_message_actor_id: Callable,
        log_incoming: Callable,
        user_logger: logging.Logger,
        show_music_screen: Callable,
        music_menu_markup: Callable,
        logger: logging.Logger,
    ) -> None:
        self._bot = bot
        self._music_pending = music_pending
        self._session_key = session_key
        self._cancel_music_search = cancel_music_search
        self._cancel_popular_search = cancel_popular_search
        self._get_message_actor_id = get_message_actor_id
        self._log_incoming = log_incoming
        self._user_logger = user_logger
        self._show_music_screen = show_music_screen
        self._music_menu_markup = music_menu_markup
        self._logger = logger

    def show(self, message) -> None:
        """Render the music menu for the current Telegram chat and actor."""
        chat_id = message.chat.id
        actor_id = self._get_message_actor_id(message)
        scope_key = self._session_key(chat_id, actor_id)
        # Switch input routing before performing the menu action.
        self._music_pending.pop(scope_key, None)
        upload_may_complete = False
        if (
            isinstance(actor_id, int)
            and not isinstance(actor_id, bool)
            and actor_id > 0
        ):
            upload_may_complete = bool(
                self._cancel_music_search(
                    chat_id,
                    actor_id=actor_id,
                    clear_awaiting_clue=True,
                )
            )
        if (
            self._cancel_popular_search is not None
            and isinstance(actor_id, int)
            and not isinstance(actor_id, bool)
            and actor_id > 0
        ):
            self._cancel_popular_search(
                chat_id=chat_id,
                actor_id=actor_id,
            )
        if upload_may_complete:
            self._bot.send_message(
                chat_id,
                "Предыдущая отправка аудио уже началась и может завершиться отдельно.",
            )
        self._user_logger.info(self._log_incoming(message, "меню музыки"))
        if actor_id is None:
            self._bot.send_message(
                chat_id,
                "В анонимном режиме меню не может связать следующие сообщения с твоим запросом. "
                "Отправь запрос целиком одним сообщением.",
            )
            return
        self._show_music_screen(
            chat_id,
            "Что будем слушать?\nВыбери, что хочешь сделать.",
            self._music_menu_markup(),
            "menu",
            actor_id=actor_id,
        )
        self._logger.info("Показано главное меню музыки. Чат: %s.", chat_id)
