"""Presentation and persistence of resolved lyric records."""

from __future__ import annotations

import logging
from collections.abc import Callable

from music.presentation.telegram.session import MusicSearchSession


class MusicLyricsPresenter:
    """Paginate, cache, display, and record a resolved lyric selection."""

    def __init__(
        self,
        *,
        bot,
        lyrics_service,
        split_lyrics_pages: Callable[[str], list[str]],
        log_lyrics_event: Callable[..., None],
        music_pending,
        store_lyrics_state: Callable[..., None],
        show_lyrics_page: Callable[..., None],
        ai_service,
        logger: logging.Logger,
    ) -> None:
        self._bot = bot
        self._lyrics_service = lyrics_service
        self._split_lyrics_pages = split_lyrics_pages
        self._log_lyrics_event = log_lyrics_event
        self._music_pending = music_pending
        self._store_lyrics_state = store_lyrics_state
        self._show_lyrics_page = show_lyrics_page
        self._ai_service = ai_service
        self._logger = logger

    def deliver_lyrics_record(
        self,
        chat_id: int,
        actor_id: int,
        scope_key: tuple[int, int],
        session: MusicSearchSession,
        record: dict,
        mode: str,
        *,
        message_id: int | None = None,
    ) -> bool:
        """Publish lyrics or a terminal failure message; False means cancelled."""
        if session.cancel_event.is_set():
            return False
        lyrics_text = self._lyrics_service._plain_lyrics(record)
        pages = self._split_lyrics_pages(lyrics_text)
        if not pages:
            session.phase = "completed"
            session.awaiting_clue_expires_at = None
            self._log_lyrics_event(
                chat_id,
                actor_id,
                "lyrics_lookup" if mode == "lyrics" else "lyrics_continue_lookup",
                "not_found",
                session=session,
                track_id=str(record.get("id") or "-"),
                reason="record_has_no_usable_lyrics",
            )
            self._bot.send_message(
                chat_id,
                "Не удалось найти текст песни. Попробуй другую песню или пришли фрагмент текста.",
            )
            return True

        track_id = str(record.get("id") or "")
        if not track_id:
            session.phase = "completed"
            session.awaiting_clue_expires_at = None
            self._log_lyrics_event(
                chat_id,
                actor_id,
                "lyrics_lookup" if mode == "lyrics" else "lyrics_continue_lookup",
                "failed",
                session=session,
                reason="lyrics_record_missing_id",
            )
            self._bot.send_message(
                chat_id,
                "Не получилось получить текст песни. Попробуй ещё раз немного позже.",
            )
            return True

        session.candidates = [
            {
                "id": track_id,
                "artist": str(record.get("artistName") or "").strip(),
                "title": str(record.get("trackName") or "").strip(),
            }
        ]
        first_page = 0
        if mode == "lyrics":
            self._music_pending.pop(scope_key, None)
        else:
            terms = record.get("_query_terms") or {}
            fragment = terms.get("lyric_fragment")
            if fragment:
                normalized_fragment = " ".join(fragment.casefold().split())
                for index, page in enumerate(pages):
                    if normalized_fragment in " ".join(page.casefold().split()):
                        first_page = min(index + 1, len(pages) - 1)
                        break

        with session.ui_lock:
            if session.cancel_event.is_set():
                return False
            self._store_lyrics_state(
                scope_key,
                track_id,
                pages,
                (
                    f"{record.get('artistName') or 'Неизвестный исполнитель'} — "
                    f"{record.get('trackName') or 'Без названия'}"
                ),
                mode or "lyrics",
                last_page=first_page,
            )
            self._show_lyrics_page(
                chat_id, scope_key, track_id, first_page, message_id=message_id
            )
            session.phase = "completed"
            session.awaiting_clue_expires_at = None
        song_artist = str(record.get("artistName") or "").strip()
        song_title = str(record.get("trackName") or "").strip()
        if song_artist and song_title and not session.cancel_event.is_set():
            try:
                self._ai_service.remember_song(
                    chat_id,
                    {
                        "artist": song_artist,
                        "title": song_title,
                        "url": str(record.get("url") or ""),
                    },
                    actor_id=actor_id,
                )
            except Exception:
                self._logger.warning(
                    "[MUSIC][LYRICS][CONTEXT_SAVE_FAILED] chat=%s actor=%s",
                    chat_id,
                    actor_id,
                    exc_info=True,
                )
        # Mark the result complete before metrics perform synchronous SQLite I/O.
        # The user may send a correction immediately after the lyrics message appears.
        self._log_lyrics_event(
            chat_id,
            actor_id,
            "lyrics_lookup" if mode == "lyrics" else "lyrics_continue_lookup",
            "success",
            session=session,
            track_id=track_id,
            page=first_page + 1,
            total_pages=len(pages),
        )
        return True
