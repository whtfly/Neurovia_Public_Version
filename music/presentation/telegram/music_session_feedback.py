"""Session feedback state transitions shared by Telegram music workflows."""

from __future__ import annotations

import inspect
import time
from collections.abc import Callable

from music.presentation.telegram.session import MusicSearchSession


class MusicSessionFeedback:
    """Remember rejected identities and open bounded clue-refinement windows."""

    def __init__(
        self,
        *,
        bot,
        awaiting_clue_ttl_seconds: float,
        normalise_track_identity: Callable[[str, str], tuple[str, str]],
    ) -> None:
        self._bot = bot
        self._awaiting_clue_ttl_seconds = awaiting_clue_ttl_seconds
        self._normalise_track_identity = normalise_track_identity

    def remember_rejected_candidate(self, session: MusicSearchSession) -> None:
        """Persist the current result identity before requesting a replacement clue."""
        rejected = session.candidates[0] if session.candidates else None
        if not isinstance(rejected, dict):
            return
        rejected_id = rejected.get("id")
        if rejected_id is not None:
            session.rejected_track_ids.add(str(rejected_id))
        artist = str(rejected.get("artist") or rejected.get("artistName") or "").strip()
        title = str(rejected.get("title") or rejected.get("trackName") or "").strip()
        if artist and title:
            session.rejected_tracks.add(self._normalise_track_identity(artist, title))

    def activate_awaiting_clue(
        self,
        chat_id: int,
        session: MusicSearchSession,
        *,
        send_prompt: bool = True,
    ) -> None:
        """Open a bounded window for one explicit music refinement."""
        with session.ui_lock:
            if session.cancel_event.is_set():
                return
            session.phase = "awaiting_clue"
            session.awaiting_clue_expires_at = (
                time.monotonic() + self._awaiting_clue_ttl_seconds
            )
            if send_prompt:
                from telebot import types

                keyboard = types.InlineKeyboardMarkup()
                keyboard.add(
                    types.InlineKeyboardButton(
                        "Отменить уточнение",
                        callback_data=(
                            f"music:cancel_clue:{session.session_id}:{session.owner_id}"
                        ),
                    )
                )
                prompt = (
                    "Понял, это не та песня. Пришли ещё одну строчку или имя исполнителя — "
                    "добавлю к предыдущей подсказке. Окно уточнения действует 3 минуты."
                )
                send_message = self._bot.send_message
                try:
                    parameters = inspect.signature(send_message).parameters
                except (TypeError, ValueError):
                    parameters = {}
                accepts_keywords = any(
                    parameter.kind is inspect.Parameter.VAR_KEYWORD
                    for parameter in parameters.values()
                )
                if "reply_markup" in parameters or accepts_keywords:
                    message = send_message(
                        chat_id,
                        prompt,
                        reply_markup=keyboard,
                    )
                else:
                    # Minimal bot adapters may implement only send_message(chat, text).
                    message = send_message(chat_id, prompt)
                message_id = getattr(message, "message_id", None)
                if message_id is not None:
                    session.ui_message_ids.add(message_id)
                    session.status_message_id = message_id
