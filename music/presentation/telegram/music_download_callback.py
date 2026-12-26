"""Telegram callback adapter for selecting and downloading music results."""

from __future__ import annotations

import logging
from collections.abc import Callable


class MusicDownloadCallbackWorkflow:
    """Validate a download callback against its owning session before dispatch."""

    def __init__(
        self,
        *,
        bot,
        current_session: Callable,
        record_user_callback: Callable,
        start_download: Callable,
        logger: logging.Logger,
        safe_answer_callback_query: Callable,
    ) -> None:
        self._bot = bot
        self._current_session = current_session
        self._record_user_callback = record_user_callback
        self._start_download = start_download
        self._logger = logger
        self._safe_answer_callback_query = safe_answer_callback_query

    def handle(self, call) -> None:
        """Validate and dispatch one Telegram audio-result selection."""
        self._safe_answer_callback_query(self._bot, call.id)
        chat_id = call.message.chat.id
        actor_id = getattr(call.from_user, "id", None)
        if not isinstance(actor_id, int) or isinstance(actor_id, bool) or actor_id <= 0:
            return

        try:
            parts = call.data.split(":")
            if len(parts) != 4 or parts[0] != "ytdl":
                return
            _, session_raw, generation_raw, index_raw = parts
            session_id = int(session_raw)
            generation = int(generation_raw)
            index = int(index_raw)
        except (TypeError, ValueError):
            return

        session = self._current_session(
            chat_id,
            session_id,
            actor_id=actor_id,
        )
        if session is None:
            self._bot.send_message(
                chat_id, "Эта выдача уже устарела. Поищи трек заново."
            )
            return
        if session.ui_generation != generation:
            self._bot.send_message(
                chat_id, "Эта выдача уже устарела. Поищи трек заново."
            )
            return
        if session.phase in {"download_queued", "downloading"}:
            self._bot.send_message(
                chat_id, "Этот трек уже скачивается. Подожди завершения."
            )
            return
        if session.phase != "audio_candidates":
            self._bot.send_message(
                chat_id, "Эта выдача уже устарела. Поищи трек заново."
            )
            return
        if call.message.message_id != session.results_message_id:
            return

        # The download workflow owns the CAS transition, guard admission and
        # queue submission. It removes the keyboard only after the worker is
        # accepted; editing here would destroy a usable keyboard on rejection.
        session.upload_delivery_confirmed = False
        self._record_user_callback(call)
        self._start_download(
            chat_id,
            session,
            index,
            call.message.message_id,
            actor_id,
        )
