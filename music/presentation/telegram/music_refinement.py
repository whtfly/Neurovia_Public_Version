"""Session-aware handling of follow-up music clues and corrections."""

from __future__ import annotations

import logging
import re
from collections.abc import Callable

from music.application.search_intent import (
    MAX_MUSIC_CLUE_LENGTH,
    recent_music_clues,
)
from music.presentation.telegram.session import MusicSearchSession


class MusicRefinementWorkflow:
    """Route follow-up messages without stealing ordinary conversation."""

    def __init__(
        self,
        *,
        bot,
        current_session: Callable[..., MusicSearchSession | None],
        should_ignore_long_audio_refinement: Callable[[MusicSearchSession, str], bool],
        detect_session_music_variant: Callable[[MusicSearchSession, str], str | None],
        acquire_music_request: Callable[..., tuple[object, bool]],
        create_session: Callable[..., MusicSearchSession],
        build_music_variant_query: Callable[..., str],
        clear_session_guard: Callable[[MusicSearchSession], None],
        search_audio: Callable[..., None],
        is_explicit_music_rejection: Callable[[str], bool],
        is_music_feedback_only: Callable[[str], bool],
        remember_rejected_candidate: Callable[[MusicSearchSession], None],
        activate_awaiting_clue: Callable[..., None],
        cancel_music_search: Callable[..., bool],
        extract_artist_search_query: Callable[[str], str | None],
        set_session_id: Callable[[int], None],
        system_reply_buttons,
        looks_like_non_music_request: Callable[[str], bool],
        is_artist_hint: Callable[[str], bool],
        is_music_status_question: Callable[[str], bool],
        is_short_music_clue: Callable[[str], bool],
        is_music_refinement: Callable[[str], bool],
        clean_music_clue: Callable[[str], str],
        release_unowned_session_guard: Callable[[MusicSearchSession], None],
        run_explicit_lyrics_search: Callable[[int, MusicSearchSession, str], None],
        run_lyrics_search: Callable[[int, MusicSearchSession, str], None],
        logger: logging.Logger,
    ) -> None:
        self._bot = bot
        self._current_session = current_session
        self._should_ignore_long_audio_refinement = should_ignore_long_audio_refinement
        self._detect_session_music_variant = detect_session_music_variant
        self._acquire_music_request = acquire_music_request
        self._create_session = create_session
        self._build_music_variant_query = build_music_variant_query
        self._clear_session_guard = clear_session_guard
        self._search_audio = search_audio
        self._is_explicit_music_rejection = is_explicit_music_rejection
        self._is_music_feedback_only = is_music_feedback_only
        self._remember_rejected_candidate = remember_rejected_candidate
        self._activate_awaiting_clue = activate_awaiting_clue
        self._cancel_music_search = cancel_music_search
        self._extract_artist_search_query = extract_artist_search_query
        self._set_session_id = set_session_id
        self._system_reply_buttons = system_reply_buttons
        self._looks_like_non_music_request = looks_like_non_music_request
        self._is_artist_hint = is_artist_hint
        self._is_music_status_question = is_music_status_question
        self._is_short_music_clue = is_short_music_clue
        self._is_music_refinement = is_music_refinement
        self._clean_music_clue = clean_music_clue
        self._release_unowned_session_guard = release_unowned_session_guard
        self._run_explicit_lyrics_search = run_explicit_lyrics_search
        self._run_lyrics_search = run_lyrics_search
        self._logger = logger

    def _send_session_message(
        self,
        chat_id: int,
        session: MusicSearchSession,
        text: str,
    ):
        """Send and track a session message atomically with cancellation."""
        with session.ui_lock:
            if session.cancel_event.is_set():
                return None
            message = self._bot.send_message(chat_id, text)
            message_id = getattr(message, "message_id", None)
            if isinstance(message_id, int):
                session.ui_message_ids.add(message_id)
                session.status_message_id = message_id
            return message

    def handle_music_refinement(
        self,
        chat_id: int,
        user_text: str,
        actor_id: int | None = None,
        on_admitted: Callable[[], None] | None = None,
    ) -> bool:
        """Handle corrections and extra lyric lines in the sender's own scope."""

        def notify_admitted() -> None:
            """Emit deferred RequestGuard warnings after refinement admission."""
            if callable(on_admitted):
                try:
                    on_admitted()
                except Exception:
                    self._logger.exception(
                        "Не удалось записать принятое входящее сообщение."
                    )

        if not isinstance(actor_id, int) or isinstance(actor_id, bool) or actor_id <= 0:
            actor_id = 0

        if actor_id == 0:
            # No stable sender identity means a follow-up cannot be attributed
            # safely to one of several anonymous group operations.
            return False

        session = self._current_session(chat_id, actor_id=actor_id)
        if session is None:
            return False

        if self._should_ignore_long_audio_refinement(session, user_text):
            return False

        # Version requests such as "speed up" refine the active music search.
        # Route them here instead of sending them to the general AI handler,
        # which could classify them as a new search and replace the old session.
        variant = self._detect_session_music_variant(session, user_text)
        if variant:
            clues = recent_music_clues(session.clues)
            if clues or session.candidates:
                guard_id, allowed = self._acquire_music_request(
                    chat_id, actor_id, len(user_text or "")
                )
                if not allowed:
                    return True
                upload_may_complete = bool(
                    self._cancel_music_search(chat_id, actor_id=actor_id)
                )
                updated_session = self._create_session(
                    chat_id, clues, actor_id=actor_id
                )
                updated_session.candidates = list(session.candidates[:1])
                updated_session.rejected_track_ids = set(session.rejected_track_ids)
                updated_session.rejected_tracks = set(session.rejected_tracks)
                updated_session.guard_user_id = guard_id
                self._set_session_id(updated_session.session_id)
                variant_query = self._build_music_variant_query(
                    clues,
                    updated_session.candidates,
                    variant,
                )
                self._logger.info(
                    "[MUSIC][SESSION][VARIANT] variant=%s chat=%s search=%s",
                    variant,
                    chat_id,
                    updated_session.session_id,
                )
                notify_admitted()
                try:
                    if (
                        self._send_session_message(
                            chat_id,
                            updated_session,
                            (
                                "Предыдущая отправка аудио уже началась и может завершиться отдельно.\n\n"
                                if upload_may_complete
                                else ""
                            )
                            + f"Понял, ищу эту песню в версии {variant}…",
                        )
                        is None
                    ):
                        self._release_unowned_session_guard(updated_session)
                        return True
                except Exception:
                    self._clear_session_guard(updated_session)
                    raise
                self._search_audio(chat_id, updated_session, variant_query)
                return True

        feedback_requested = (
            self._is_explicit_music_rejection(user_text)
            if session.phase in {"completed", "awaiting_clue"}
            else self._is_music_feedback_only(user_text)
        )
        if session.phase == "completed":
            if not feedback_requested:
                return False
            self._remember_rejected_candidate(session)
            notify_admitted()
            self._activate_awaiting_clue(chat_id, session)
            return True

        if session.phase == "awaiting_clue":
            if feedback_requested:
                self._remember_rejected_candidate(session)
                notify_admitted()
                self._activate_awaiting_clue(chat_id, session)
                return True
            if (
                user_text.startswith("/")
                or user_text in self._system_reply_buttons
                or self._looks_like_non_music_request(user_text)
            ):
                session.phase = "completed"
                session.awaiting_clue_expires_at = None
                self._logger.info(
                    "[MUSIC][SESSION][CLUE_WINDOW_CLEARED] trace_id=%s chat=%s user=%s search=%s reason=non_music_input",
                    session.trace_id,
                    chat_id,
                    actor_id,
                    session.session_id,
                )
                return False

        if user_text.strip().casefold() in {"назад", "отмена"}:
            upload_may_complete = bool(
                self._cancel_music_search(chat_id, actor_id=actor_id)
            )
            notify_admitted()
            self._bot.send_message(
                chat_id,
                (
                    "Поиск отменён. Предыдущая отправка аудио уже началась и может завершиться отдельно."
                    if upload_may_complete
                    else "Музыкальный поиск отменён."
                ),
            )
            return True

        artist_query = self._extract_artist_search_query(user_text)
        if artist_query and len(artist_query) > MAX_MUSIC_CLUE_LENGTH:
            self._send_session_message(
                chat_id,
                session,
                "Запрос слишком длинный. Максимальная длина — 500 символов.",
            )
            return True
        if artist_query and session.mode != "lyrics":
            guard_id, allowed = self._acquire_music_request(
                chat_id, actor_id, len(user_text or "")
            )
            if not allowed:
                return True
            upload_may_complete = bool(
                self._cancel_music_search(chat_id, actor_id=actor_id)
            )
            artist_session = self._create_session(
                chat_id, [artist_query], actor_id=actor_id
            )
            artist_session.guard_user_id = guard_id
            self._set_session_id(artist_session.session_id)
            self._logger.info(
                "[MUSIC][ARTIST][DIRECT_SEARCH] artist_len=%s chat=%s search=%s",
                len(artist_query),
                chat_id,
                artist_session.session_id,
            )
            notify_admitted()
            try:
                if (
                    self._send_session_message(
                        chat_id,
                        artist_session,
                        (
                            "Предыдущая отправка аудио уже началась и может завершиться отдельно.\n\n"
                            if upload_may_complete
                            else ""
                        )
                        + f"Ищу песни исполнителя: {artist_query}",
                    )
                    is None
                ):
                    self._release_unowned_session_guard(artist_session)
                    return True
            except Exception:
                self._clear_session_guard(artist_session)
                raise
            self._search_audio(chat_id, artist_session, artist_query)
            return True

        words = user_text.split()
        # Во время активного сетевого поиска не перехватываем обычную
        # переписку. Принимать свободные подсказки можно только тогда,
        # когда бот явно ждёт уточнение или уже показал результаты.
        accepts_free_clue = session.phase in {
            "song_candidates",
            "audio_candidates",
            "awaiting_clue",
        }
        is_explicit_artist_hint = self._is_artist_hint(user_text)
        is_search_in_progress = session.phase in {
            "lyrics_search",
            "audio_search",
        }

        if self._is_music_status_question(user_text):
            if session.phase == "awaiting_clue":
                response = (
                    "Я сохранил предыдущую подсказку, но пока жду от тебя "
                    "ещё одну строчку из песни или имя исполнителя."
                )
            elif session.phase in {"song_candidates", "audio_candidates"}:
                response = (
                    "Варианты уже отправлены выше. Выбери песню кнопкой "
                    "или пришли ещё одну строчку/имя исполнителя для уточнения."
                )
            else:
                response = (
                    "Поиск ещё выполняется. Подожди немного — я пришлю результаты сюда."
                )
            notify_admitted()
            self._bot.send_message(chat_id, response)
            return True
        normalized = re.sub(r"[^\w]", "", user_text.lower())
        is_short_ambiguous = len(words) <= 2 or normalized in {
            "да",
            "нет",
            "неа",
            "ага",
            "ахах",
            "жиза",
            "ок",
            "окей",
            "ладно",
            "понял",
            "понятно",
            "спасибо",
            "привет",
            "здравствуй",
            "здравствуйте",
            "пока",
            "доброе",
            "адин",
            "один",
            "проста",
            "просто",
        }
        has_lyric_context_marker = any(
            marker in user_text.lower()
            for marker in (
                "строчк",
                "припев",
                "текст",
                "слова",
                "поет",
                "поёт",
                "исполнитель",
                "певец",
                "группа",
                "там еще",
                "там ещё",
            )
        )
        is_long_clue = (
            not is_short_ambiguous
            and len(words) >= 5
            and (
                accepts_free_clue
                or (is_search_in_progress and has_lyric_context_marker)
            )
        )
        is_single_artist_hint = (
            accepts_free_clue
            and len(words) == 1
            and len(normalized) >= 3
            and not is_short_ambiguous
        )
        # After an explicit rejection, users often send a short artist name
        # or a 2-4 word lyric fragment ("Пошлая Молли", "буду твоим песиком").
        # These are valid clues in this phase, not ordinary chat messages.
        is_waiting_short_clue = (
            session.phase == "awaiting_clue" and self._is_short_music_clue(user_text)
        )
        if not (
            self._is_music_refinement(user_text)
            or self._is_music_feedback_only(user_text)
            or is_long_clue
            or is_explicit_artist_hint
            or is_single_artist_hint
            or is_waiting_short_clue
        ):
            # Ordinary conversation must not cancel an independent music search.
            # The search keeps running while the message is handled by the AI.
            return False

        if feedback_requested:
            self._remember_rejected_candidate(session)
            notify_admitted()
            self._activate_awaiting_clue(chat_id, session)
            return True

        clue = self._clean_music_clue(user_text)
        if len(clue) > MAX_MUSIC_CLUE_LENGTH:
            self._send_session_message(
                chat_id,
                session,
                "Подсказка слишком длинная. Максимальная длина — 500 символов.",
            )
            return True
        clue_history = list(session.clues)
        if clue and clue not in clue_history:
            clue_history.append(clue)
        clues = recent_music_clues(clue_history)

        if not clues:
            notify_admitted()
            self._bot.send_message(chat_id, "Пришли ещё несколько слов из песни.")
            return True

        guard_id, allowed = self._acquire_music_request(
            chat_id, actor_id, len(user_text or "")
        )
        if not allowed:
            return True
        notify_admitted()
        new_session = self._create_session(
            chat_id, clues, actor_id=actor_id, mode=session.mode
        )
        new_session.lyrics_mode = session.lyrics_mode
        new_session.rejected_track_ids = set(session.rejected_track_ids)
        new_session.rejected_tracks = set(session.rejected_tracks)
        new_session.guard_user_id = guard_id
        self._set_session_id(new_session.session_id)
        query = new_session.clues[-1]
        if (
            new_session.mode == "lyrics"
            and len(new_session.clues) > 1
            and len(new_session.clues[-2].split()) <= 4
        ):
            # Preserve a short earlier clue as additional evidence during lyrics refinement.
            query = " ".join(new_session.clues[-2:])
        self._logger.info(
            "Получено уточнение музыкального поиска. Чат: %s, поиск: %s, подсказок: %s.",
            chat_id,
            new_session.session_id,
            len(new_session.clues),
        )

        try:
            if (
                self._send_session_message(
                    chat_id,
                    new_session,
                    "Окей, учитываю предыдущие слова и новую подсказку. Ищу ещё раз...",
                )
                is None
            ):
                self._release_unowned_session_guard(new_session)
                return True
        except Exception:
            self._release_unowned_session_guard(new_session)
            raise
        if new_session.mode == "lyrics":
            self._run_explicit_lyrics_search(chat_id, new_session, query)
        else:
            self._run_lyrics_search(chat_id, new_session, query)
        return True
