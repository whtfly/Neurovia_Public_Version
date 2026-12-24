"""Telegram lyrics page rendering and persistent-cache restoration."""

from __future__ import annotations

import logging
from collections.abc import Callable


class MusicLyricsPagePresenter:
    """Own pagination markup, page delivery, and persistent lyric restoration."""

    def __init__(
        self,
        *,
        bot,
        types_module,
        sessions: dict,
        sessions_lock,
        lyrics_service,
        lyrics_key: Callable,
        get_lyrics_pages: Callable,
        get_lyrics_mode: Callable,
        get_lyrics_title: Callable,
        set_lyrics_last_page: Callable,
        store_lyrics_state: Callable,
        split_lyrics_pages: Callable[[str], list[str]],
        show_music_screen: Callable,
        safe_answer_callback_query: Callable,
        logger: logging.Logger,
    ) -> None:
        self._bot = bot
        self._types = types_module
        self._sessions = sessions
        self._sessions_lock = sessions_lock
        self._lyrics_service = lyrics_service
        self._lyrics_key = lyrics_key
        self._get_lyrics_pages = get_lyrics_pages
        self._get_lyrics_mode = get_lyrics_mode
        self._get_lyrics_title = get_lyrics_title
        self._set_lyrics_last_page = set_lyrics_last_page
        self._store_lyrics_state = store_lyrics_state
        self._split_lyrics_pages = split_lyrics_pages
        self._show_music_screen = show_music_screen
        self._safe_answer_callback_query = safe_answer_callback_query
        self._logger = logger

    def lyrics_page_markup(
        self,
        scope_key: tuple[int, int],
        track_id: str,
        page_index: int,
    ):
        """Build previous, next, continuation, rejection, and menu controls."""
        cache_key = self._lyrics_key(scope_key, track_id)
        pages = self._get_lyrics_pages(scope_key, track_id) or []
        buttons = []
        if page_index > 0:
            buttons.append(
                self._types.InlineKeyboardButton(
                    "‹",
                    callback_data=(
                        f"music:lyrics:page:{track_id}:{page_index - 1}:{scope_key[1]}"
                    ),
                )
            )
        if page_index + 1 < len(pages):
            buttons.append(
                self._types.InlineKeyboardButton(
                    "›",
                    callback_data=(
                        f"music:lyrics:page:{track_id}:{page_index + 1}:{scope_key[1]}"
                    ),
                )
            )
        keyboard = self._types.InlineKeyboardMarkup(row_width=2)
        if buttons:
            keyboard.row(*buttons)
        if self._get_lyrics_mode(cache_key) == "continue":
            keyboard.add(
                self._types.InlineKeyboardButton(
                    "Продолжить песню",
                    callback_data=(
                        f"music:lyrics:continue:{track_id}:{page_index}:{scope_key[1]}"
                    ),
                )
            )
        with self._sessions_lock:
            active_session = self._sessions.get(scope_key)
        if active_session is not None and active_session.candidates:
            selected = active_session.candidates[0]
            if (
                isinstance(selected, dict)
                and str(selected.get("id") or "") == str(track_id)
                and str(selected.get("artist") or "").strip()
                and str(selected.get("title") or "").strip()
            ):
                keyboard.add(
                    self._types.InlineKeyboardButton(
                        "Найти аудио",
                        callback_data=(f"music:lyrics:audio:{track_id}:{scope_key[1]}"),
                    )
                )
            if (
                isinstance(selected, dict)
                and str(selected.get("id") or "") == str(track_id)
                and active_session.audio_results
            ):
                keyboard.add(
                    self._types.InlineKeyboardButton(
                        "Вернуться к аудиорезультатам",
                        callback_data=(
                            f"music:lyrics:audio:back:{track_id}:{scope_key[1]}"
                        ),
                    )
                )
            keyboard.add(
                self._types.InlineKeyboardButton(
                    "Не та песня?",
                    callback_data=(
                        f"music:reject:{active_session.session_id}:{scope_key[1]}"
                    ),
                )
            )
        keyboard.add(
            self._types.InlineKeyboardButton(
                "В музыкальное меню",
                callback_data=f"music:menu:{scope_key[1]}",
            )
        )
        return keyboard

    def show_lyrics_page(
        self,
        chat_id: int,
        scope_key: tuple[int, int],
        track_id: str,
        page_index: int,
        message_id: int | None = None,
    ) -> None:
        """Render one lyrics page or edit the message that already owns it."""
        cache_key = self._lyrics_key(scope_key, track_id)
        pages = self._get_lyrics_pages(scope_key, track_id)
        if not pages or not 0 <= page_index < len(pages):
            return
        text = self._format_page(pages, page_index)
        title = self._get_lyrics_title(scope_key, track_id)
        if title:
            text = f"{title}\n\n{text}"
        markup = self.lyrics_page_markup(scope_key, track_id, page_index)
        if message_id is None:
            self._show_music_screen(
                chat_id,
                text,
                markup,
                "lyrics_page",
                actor_id=scope_key[1],
            )
        else:
            self._bot.edit_message_text(
                text,
                chat_id=chat_id,
                message_id=message_id,
                reply_markup=markup,
                parse_mode=None,
            )
        self._set_lyrics_last_page(cache_key, page_index)

    @staticmethod
    def _format_page(pages: list[str], page_index: int) -> str:
        return f"Текст · Страница {page_index + 1}/{len(pages)}\n\n{pages[page_index]}"

    def restore_lyrics_track(
        self,
        scope_key: tuple[int, int],
        track_id: str,
    ) -> list[str]:
        """Restore an LRCLIB text from persistent cache after RAM loss."""
        cache_key = self._lyrics_key(scope_key, track_id)
        pages = self._get_lyrics_pages(scope_key, track_id)
        if pages:
            return pages
        try:
            record = self._lyrics_service.get_lyrics_record(track_id)
        except Exception:
            self._logger.warning(
                "[MUSIC][LYRICS][CACHE_RESTORE_FAILED] chat=%s track_id=%s",
                scope_key[0],
                track_id,
                exc_info=True,
            )
            return []
        if not isinstance(record, dict):
            return []
        try:
            pages = self._split_lyrics_pages(self._lyrics_service._plain_lyrics(record))
        except Exception:
            self._logger.warning(
                "[MUSIC][LYRICS][CACHE_RESTORE_INVALID] chat=%s track_id=%s",
                scope_key[0],
                track_id,
                exc_info=True,
            )
            return []
        if not pages:
            return []
        self._store_lyrics_state(
            scope_key,
            track_id,
            pages,
            (
                f"{record.get('artistName') or 'Неизвестный исполнитель'} — "
                f"{record.get('trackName') or 'Без названия'}"
            ),
            self._get_lyrics_mode(cache_key) or "lyrics",
            make_active=False,
        )
        return pages

    def handle_stale_callback(self, call, chat_id: int, track_id: str) -> None:
        """Remove stale page controls and acknowledge the expired callback."""
        self._safe_answer_callback_query(
            self._bot,
            call.id,
            text="Текст устарел, повторите поиск",
            show_alert=False,
        )
        try:
            self._bot.edit_message_reply_markup(
                chat_id=chat_id,
                message_id=call.message.message_id,
                reply_markup=None,
            )
        except Exception:
            self._logger.debug(
                "[MUSIC][LYRICS][STALE_KEYBOARD_REMOVE_FAILED] chat=%s track_id=%s",
                chat_id,
                track_id,
                exc_info=True,
            )
