"""Build the shared Telegram music screen and lyrics UI runtime."""

from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import Any

from music.presentation.telegram.lyrics_ui import LyricsUIState, split_lyrics_pages
from music.presentation.telegram.music_lyrics_page_presenter import (
    MusicLyricsPagePresenter,
)
from music.presentation.telegram.music_screen_manager import MusicScreenManager


@dataclass(frozen=True)
class MusicHandlerUIRuntime:
    """Presentation state and callbacks shared by music handler workflows."""

    screen_manager: MusicScreenManager
    lyrics_state: LyricsUIState
    lyrics_page_presenter: MusicLyricsPagePresenter

    @property
    def music_ui_messages(self) -> dict:
        """Expose the current screen-message registry to callback routing."""
        return self.screen_manager.messages

    @property
    def music_ui_states(self) -> dict:
        """Expose current screen states for compatibility callbacks."""
        return self.screen_manager.states

    @property
    def music_ui_access(self) -> dict:
        """Expose the access metadata for active music screens."""
        return self.screen_manager.access

    def prune_music_ui_state(self, now: float | None = None) -> None:
        """Expire stale screen and lyrics UI state."""
        self.screen_manager.prune(now)

    def show_music_screen(
        self,
        chat_id: int,
        text: str,
        reply_markup: Any,
        state: str,
        message_id: int | None = None,
        actor_id: int | None = None,
    ) -> None:
        """Show or replace one scoped music screen."""
        self.screen_manager.show(
            chat_id,
            text,
            reply_markup,
            state,
            message_id=message_id,
            actor_id=actor_id,
        )

    def delete_music_screen(
        self,
        chat_id: int,
        actor_id: int | None = None,
        *,
        preserve_active_session: bool = False,
        preserve_lyrics_page_markup: bool = False,
    ) -> None:
        """Delete a screen unless a replacement session or lyrics page owns it."""
        self.screen_manager.delete(
            chat_id,
            actor_id=actor_id,
            preserve_active_session=preserve_active_session,
            preserve_lyrics_page_markup=preserve_lyrics_page_markup,
        )

    def lyrics_page_markup(
        self,
        scope_key: tuple[int, int],
        track_id: str,
        page_index: int,
    ):
        """Build navigation markup for one lyrics page."""
        return self.lyrics_page_presenter.lyrics_page_markup(
            scope_key, track_id, page_index
        )

    def show_lyrics_page(
        self,
        chat_id: int,
        scope_key: tuple[int, int],
        track_id: str,
        page_index: int,
        message_id: int | None = None,
    ) -> None:
        """Render a lyrics page, editing an existing message when supplied."""
        self.lyrics_page_presenter.show_lyrics_page(
            chat_id, scope_key, track_id, page_index, message_id
        )

    def restore_lyrics_track(
        self,
        scope_key: tuple[int, int],
        track_id: str,
    ) -> list[str]:
        """Restore cached lyrics pages after a callback or process restart."""
        return self.lyrics_page_presenter.restore_lyrics_track(scope_key, track_id)

    def handle_stale_lyrics_callback(
        self,
        call,
        chat_id: int,
        track_id: str,
    ) -> None:
        """Answer a stale lyrics callback and offer a fresh lookup."""
        self.lyrics_page_presenter.handle_stale_callback(call, chat_id, track_id)


def build_music_handler_ui_runtime(
    *,
    bot,
    sessions: dict,
    sessions_lock,
    lyrics_service,
    session_key,
    message_renderer,
    types_module,
    safe_answer_callback_query,
    logger: logging.Logger,
    screen_ttl_seconds: float,
    max_screens: int,
) -> MusicHandlerUIRuntime:
    """Compose screen tracking and bounded lyrics pagination state."""
    lyrics_state = LyricsUIState()
    screen_manager = MusicScreenManager(
        bot,
        sessions_lock,
        session_key,
        message_renderer,
        ttl_seconds=screen_ttl_seconds,
        max_screens=max_screens,
        sessions=sessions,
    )
    lyrics_page_presenter = MusicLyricsPagePresenter(
        bot=bot,
        types_module=types_module,
        sessions=sessions,
        sessions_lock=sessions_lock,
        lyrics_service=lyrics_service,
        lyrics_key=lyrics_state.key,
        get_lyrics_pages=lyrics_state.get_pages,
        get_lyrics_mode=lyrics_state.get_mode,
        get_lyrics_title=lyrics_state.get_title,
        set_lyrics_last_page=lyrics_state.set_last_page,
        store_lyrics_state=lyrics_state.store,
        split_lyrics_pages=split_lyrics_pages,
        show_music_screen=screen_manager.show,
        safe_answer_callback_query=safe_answer_callback_query,
        logger=logger,
    )
    return MusicHandlerUIRuntime(
        screen_manager=screen_manager,
        lyrics_state=lyrics_state,
        lyrics_page_presenter=lyrics_page_presenter,
    )
