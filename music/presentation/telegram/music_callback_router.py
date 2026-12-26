"""Telegram callback routing for music screens and session actions."""

from __future__ import annotations

import logging
import time
from collections.abc import Callable, Mapping

from music.presentation.telegram.music_lyrics_callback import MusicLyricsCallbackMixin
from music.presentation.telegram.music_song_candidate_callback import (
    MusicSongCandidateCallbackMixin,
)
from music.presentation.telegram.session import MusicSearchSession
from music.presentation.telegram.session_store import SessionStore


class MusicCallbackRouter(
    MusicLyricsCallbackMixin,
    MusicSongCandidateCallbackMixin,
):
    """Validate callback ownership and delegate menu/lyrics/session actions."""

    def __init__(
        self,
        *,
        bot,
        safe_answer_callback_query: Callable[..., None],
        prune_music_ui_state: Callable[[], None],
        session_key: Callable[[int, int | None], tuple[int, int]],
        sessions_lock,
        session_store=None,
        sessions: dict,
        session_storage_key: Callable[[int, MusicSearchSession], tuple[int, int]],
        music_ui_messages: dict,
        music_ui_states: dict,
        music_ui_access,
        current_session: Callable[..., MusicSearchSession | None],
        is_current: Callable[[int, MusicSearchSession], bool],
        cancel_session_if_current: Callable[[int, MusicSearchSession], bool],
        record_user_callback: Callable[..., None],
        music_pending,
        set_session_id: Callable[[int], None],
        mode_logger: logging.Logger,
        remember_rejected_candidate: Callable[[MusicSearchSession], None],
        activate_awaiting_clue: Callable[..., None],
        deliver_lyrics_record: Callable[..., bool],
        log_lyrics_event: Callable[..., None],
        restore_lyrics_track: Callable[[tuple[int, int], str], list[str]],
        get_active_lyrics_track: Callable[[tuple[int, int]], str | None],
        handle_stale_lyrics_callback: Callable[..., None],
        show_lyrics_page: Callable[..., None],
        cancel_music_search: Callable[..., bool],
        cancel_popular_search,
        acquire_music_request: Callable[..., tuple[object, bool]],
        clean_provider_query_part: Callable[[object], str],
        release_unowned_session_guard: Callable[[MusicSearchSession], None],
        search_audio: Callable[..., None],
        ai_service,
        show_music_screen: Callable[..., None],
        music_menu_markup: Callable[[], object],
        music_prompts: Mapping[str, str],
        types_module,
        get_trace_id: Callable[[], str],
        logger: logging.Logger,
        run_audio_lyrics_search: Callable[..., bool] | None = None,
        send_audio_results: Callable[..., None] | None = None,
    ) -> None:
        self._bot = bot
        self._safe_answer_callback_query = safe_answer_callback_query
        self._prune_music_ui_state = prune_music_ui_state
        self._session_key = session_key
        self._sessions_lock = sessions_lock
        if session_store is None:
            session_store = SessionStore(session_key=session_key)
            session_store.sessions = sessions
            session_store.lock = sessions_lock
        self._session_store = session_store
        self._sessions = sessions
        self._session_storage_key = session_storage_key
        self._music_ui_messages = music_ui_messages
        self._music_ui_states = music_ui_states
        self._music_ui_access = music_ui_access
        self._current_session = current_session
        self._is_current = is_current
        self._cancel_session_if_current = cancel_session_if_current
        self._record_user_callback = record_user_callback
        self._music_pending = music_pending
        self._set_session_id = set_session_id
        self._mode_logger = mode_logger
        self._remember_rejected_candidate = remember_rejected_candidate
        self._activate_awaiting_clue = activate_awaiting_clue
        self._deliver_lyrics_record = deliver_lyrics_record
        self._log_lyrics_event = log_lyrics_event
        self._restore_lyrics_track = restore_lyrics_track
        self._get_active_lyrics_track = get_active_lyrics_track
        self._handle_stale_lyrics_callback = handle_stale_lyrics_callback
        self._show_lyrics_page = show_lyrics_page
        self._cancel_music_search = cancel_music_search
        self._cancel_popular_search = cancel_popular_search
        self._acquire_music_request = acquire_music_request
        self._clean_provider_query_part = clean_provider_query_part
        self._release_unowned_session_guard = release_unowned_session_guard
        self._search_audio = search_audio
        self._run_audio_lyrics_search = run_audio_lyrics_search
        self._send_audio_results = send_audio_results
        self._ai_service = ai_service
        self._show_music_screen = show_music_screen
        self._music_menu_markup = music_menu_markup
        self._music_prompts = music_prompts
        self._types = types_module
        self._get_trace_id = get_trace_id
        self._logger = logger

    def handle_music_callbacks(self, call):
        """Validate and dispatch a music callback to its owning workflow."""
        self._prune_music_ui_state()
        chat_id = call.message.chat.id
        actor_id = getattr(call.from_user, "id", None)
        action = call.data.removeprefix("music:")
        if not isinstance(actor_id, int) or isinstance(actor_id, bool) or actor_id <= 0:
            self._safe_answer_callback_query(self._bot, call.id)
            return
        scope_key = self._session_key(chat_id, actor_id)
        with self._sessions_lock:
            current_message_id = self._music_ui_messages.get(scope_key)
            current_ui_state = self._music_ui_states.get(scope_key)
            if (
                current_message_id == call.message.message_id
                and scope_key in self._music_ui_access
            ):
                self._music_ui_access[scope_key] = time.monotonic()
                self._music_ui_access.move_to_end(scope_key)

        if action.startswith("restart:"):
            try:
                session_raw, owner_raw = action.removeprefix("restart:").split(":", 1)
                session_id = int(session_raw)
                owner_id = int(owner_raw)
            except (TypeError, ValueError):
                self._safe_answer_callback_query(self._bot, call.id)
                return
            if owner_id != actor_id:
                self._safe_answer_callback_query(self._bot, call.id)
                return
            session = self._current_session(chat_id, session_id, actor_id=actor_id)
            if session is None or session.phase != "audio_candidates":
                self._safe_answer_callback_query(
                    self._bot,
                    call.id,
                    text="Эта выдача уже устарела. Запусти новый поиск.",
                )
                return
            with session.ui_lock:
                if (
                    not self._is_current(chat_id, session)
                    or session.results_message_id != call.message.message_id
                ):
                    self._safe_answer_callback_query(
                        self._bot,
                        call.id,
                        text="Эта выдача уже устарела. Запусти новый поиск.",
                    )
                    return
                session.ui_message_ids.discard(call.message.message_id)
                session.results_message_id = None
                try:
                    self._bot.delete_message(chat_id, call.message.message_id)
                except Exception:
                    self._logger.debug(
                        "Не удалось удалить список перед новым поиском.",
                        exc_info=True,
                    )
            if not self._cancel_session_if_current(chat_id, session):
                self._safe_answer_callback_query(
                    self._bot, call.id, text="Уже запущен другой поиск."
                )
                return
            self._safe_answer_callback_query(self._bot, call.id)
            self._record_user_callback(call)
            mode_session_id = self._music_pending.set(scope_key, "search")
            self._set_session_id(mode_session_id)
            self._mode_logger.info(
                "mode.activated | mode=search | source=restart_button"
            )
            keyboard = self._types.InlineKeyboardMarkup().add(
                self._types.InlineKeyboardButton("Назад", callback_data="music:menu")
            )
            self._show_music_screen(
                chat_id,
                self._music_prompts["search"],
                keyboard,
                "search",
                actor_id=actor_id,
            )
            return

        if action.startswith(("reject:", "refine:")):
            callback_kind = action.split(":", 1)[0]
            try:
                session_raw, owner_raw = action.removeprefix(
                    f"{callback_kind}:"
                ).split(":", 1)
                session_id = int(session_raw)
                owner_id = int(owner_raw)
            except (TypeError, ValueError):
                self._safe_answer_callback_query(self._bot, call.id)
                return
            if owner_id != actor_id:
                self._safe_answer_callback_query(self._bot, call.id)
                return
            session = self._current_session(chat_id, session_id, actor_id=actor_id)
            valid_phases = {"audio_candidates", "completed"}
            active_input = self._music_pending.peek_state(scope_key)
            if (
                session is None
                or session.phase not in valid_phases
                or not (
                    session.results_message_id == call.message.message_id
                    or (
                        current_message_id == call.message.message_id
                        and current_ui_state == "lyrics_page"
                    )
                )
                or active_input is not None
            ):
                self._safe_answer_callback_query(
                    self._bot, call.id, text="Окно уточнения уже закрыто."
                )
                try:
                    self._bot.edit_message_reply_markup(
                        chat_id=chat_id,
                        message_id=call.message.message_id,
                        reply_markup=None,
                    )
                except Exception:
                    self._logger.debug(
                        "[MUSIC][SESSION][STALE_CLUE_BUTTON_REMOVE_FAILED] chat=%s",
                        chat_id,
                        exc_info=True,
                    )
                return
            previous_phase = session.phase
            is_results_message = (
                session.results_message_id == call.message.message_id
            )
            with self._sessions_lock:
                if not is_results_message and (
                    self._music_ui_messages.get(scope_key) != call.message.message_id
                    or self._music_ui_states.get(scope_key) != "lyrics_page"
                ):
                    self._safe_answer_callback_query(
                        self._bot, call.id, text="Окно уточнения уже закрыто."
                    )
                    return
                transition_token = self._session_store.transition(
                    chat_id,
                    session,
                    previous_phase,
                    "awaiting_clue",
                    expected_message_id=(
                        call.message.message_id if is_results_message else None
                    ),
                    require_message_match=is_results_message,
                )
            if transition_token is None:
                self._safe_answer_callback_query(
                    self._bot,
                    call.id,
                    text="Эта выдача уже изменилась. Запусти уточнение заново.",
                )
                return
            self._record_user_callback(call)
            if callback_kind == "reject":
                self._remember_rejected_candidate(session)
            self._music_pending.set(
                scope_key,
                "clue",
                ttl_seconds=180,
                sliding=False,
                metadata={"target_session_id": session.session_id},
            )
            self._activate_awaiting_clue(chat_id, session, send_prompt=True)
            self._safe_answer_callback_query(self._bot, call.id)
            try:
                self._bot.edit_message_reply_markup(
                    chat_id=chat_id,
                    message_id=call.message.message_id,
                    reply_markup=None,
                )
            except Exception:
                self._logger.debug(
                    "[MUSIC][SESSION][CLUE_BUTTON_REMOVE_FAILED] chat=%s",
                    chat_id,
                    exc_info=True,
                )
            return

        if action.startswith("cancel_clue:"):
            try:
                session_raw, owner_raw = action.removeprefix(
                    "cancel_clue:"
                ).split(":", 1)
                session_id = int(session_raw)
                owner_id = int(owner_raw)
            except (TypeError, ValueError):
                self._safe_answer_callback_query(self._bot, call.id)
                return
            if owner_id != actor_id:
                self._safe_answer_callback_query(self._bot, call.id)
                return
            session = self._current_session(chat_id, session_id, actor_id=actor_id)
            mode_state = self._music_pending.peek_state(scope_key)
            if (
                session is None
                or session.phase != "awaiting_clue"
                or mode_state is None
                or mode_state.mode != "clue"
                or mode_state.metadata.get("target_session_id") != session.session_id
                or session.status_message_id != call.message.message_id
            ):
                self._safe_answer_callback_query(
                    self._bot, call.id, text="Окно уточнения уже закрыто."
                )
                return
            claimed_state = self._music_pending.consume_state(
                scope_key,
                expected_session_id=mode_state.session_id,
            )
            if claimed_state is None:
                self._safe_answer_callback_query(
                    self._bot, call.id, text="Уточнение уже отменено."
                )
                return
            with session.ui_lock:
                if session.phase == "awaiting_clue":
                    session.phase = "completed"
                    session.awaiting_clue_expires_at = None
                    session.status_message_id = None
            self._safe_answer_callback_query(self._bot, call.id, text="Уточнение отменено.")
            try:
                self._bot.edit_message_reply_markup(
                    chat_id=chat_id,
                    message_id=call.message.message_id,
                    reply_markup=None,
                )
            except Exception:
                self._logger.debug(
                    "[MUSIC][SESSION][CLUE_CANCEL_MARKUP_REMOVE_FAILED] chat=%s",
                    chat_id,
                    exc_info=True,
                )
            return

        if action.startswith("audio:lyrics:"):
            # The compact payload targets delivered audio; the expanded legacy
            # payload remains valid for result keyboards already sent to users.
            self._handle_audio_lyrics(call, action, chat_id, actor_id)
            return
        if action.startswith("lyrics:audio:back:"):
            self._handle_lyrics_audio_back(call, action, chat_id, actor_id, scope_key)
            return
        if action.startswith("lyrics:audio:"):
            self._handle_lyrics_audio(call, action, chat_id, actor_id, scope_key)
            return
        if action.startswith("lyrics:candidate:"):
            self._handle_lyrics_candidate(call, action, chat_id, actor_id, scope_key)
            return
        if action.startswith("lyrics:page:"):
            self._handle_lyrics_page(
                call,
                action,
                chat_id,
                actor_id,
                scope_key,
                current_message_id,
                current_ui_state,
            )
            return

        self._safe_answer_callback_query(self._bot, call.id)
        if action == "menu" or action.startswith("menu:"):
            if action.startswith("menu:"):
                if action.removeprefix("menu:") != str(actor_id):
                    return
            elif current_message_id != call.message.message_id:
                return
            self._record_user_callback(call)
            self._mode_logger.info("mode.menu.opened")
            upload_may_complete = bool(
                self._cancel_music_search(chat_id, actor_id=actor_id)
            )
            if upload_may_complete:
                self._bot.send_message(
                    chat_id,
                    "Предыдущая отправка аудио уже началась и может завершиться отдельно.",
                )
            if self._cancel_popular_search is not None:
                self._cancel_popular_search(chat_id=chat_id, actor_id=actor_id)
            self._ai_service.clear_session(chat_id, actor_id)
            self._music_pending.pop(scope_key, None)
            self._show_music_screen(
                chat_id,
                "Что будем слушать?\nВыбери, что хочешь сделать.",
                self._music_menu_markup(),
                "menu",
                actor_id=actor_id,
            )
            self._mode_logger.info("mode.menu.displayed")
            return

        if current_message_id != call.message.message_id:
            return
        if action not in self._music_prompts:
            self._logger.warning(
                "Получено неизвестное действие музыкального меню. Чат: %s, действие: %s.",
                chat_id,
                action,
            )
            return
        with self._sessions_lock:
            if self._music_ui_messages.get(scope_key) != call.message.message_id:
                return
            current_ui_state = self._music_ui_states.get(scope_key)
            if current_ui_state == action:
                return
            # Claim the menu transition atomically so concurrent callbacks
            # cannot both start the same mode workflow.
            self._music_ui_states[scope_key] = action

        self._record_user_callback(call)
        if action == "lyrics":
            self._log_lyrics_event(
                chat_id,
                actor_id,
                "lyrics_lookup",
                "requested",
                reason="menu_button_pressed",
            )
        # Selecting a music action replaces any pending Top-10 input
        # prompt owned by this user, without cancelling unrelated music work.
        if self._cancel_popular_search is not None:
            self._cancel_popular_search(chat_id=chat_id, actor_id=actor_id)
        if action == "search":
            self._cancel_music_search(chat_id, actor_id=actor_id)
        mode_session_id = self._music_pending.set(scope_key, action)
        self._set_session_id(mode_session_id)
        self._mode_logger.info("mode.activated | mode=%s", action)

        keyboard = self._types.InlineKeyboardMarkup().add(
            self._types.InlineKeyboardButton("Назад", callback_data="music:menu")
        )
        self._show_music_screen(
            chat_id,
            self._music_prompts[action],
            keyboard,
            action,
            actor_id=actor_id,
        )
        self._mode_logger.info("mode.instruction.displayed | mode=%s", action)
