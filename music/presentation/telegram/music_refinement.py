"""Session-aware handling of follow-up music clues and corrections."""

from __future__ import annotations

import logging
import re
import time
from collections.abc import Callable

from music.application.search_intent import (
    MAX_MUSIC_CLUE_LENGTH,
    detect_music_variant,
    is_gibberish_or_spam_input,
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
        acquire_music_request: Callable[..., tuple[object, bool]],
        create_session: Callable[..., MusicSearchSession],
        cancel_music_search: Callable[..., bool],
        set_session_id: Callable[[int], None],
        system_reply_buttons,
        looks_like_non_music_request: Callable[[str], bool],
        clean_music_clue: Callable[[str], str],
        release_unowned_session_guard: Callable[[MusicSearchSession], None],
        run_explicit_lyrics_search: Callable[[int, MusicSearchSession, str], None],
        run_lyrics_search: Callable[[int, MusicSearchSession, str], None],
        logger: logging.Logger,
        **legacy_dependencies,
    ) -> None:
        self._bot = bot
        self._current_session = current_session
        self._acquire_music_request = acquire_music_request
        self._create_session = create_session
        self._cancel_music_search = cancel_music_search
        self._set_session_id = set_session_id
        self._system_reply_buttons = system_reply_buttons
        self._looks_like_non_music_request = looks_like_non_music_request
        self._clean_music_clue = clean_music_clue
        self._release_unowned_session_guard = release_unowned_session_guard
        self._run_explicit_lyrics_search = run_explicit_lyrics_search
        self._run_lyrics_search = run_lyrics_search
        self._logger = logger
        self._should_ignore_long_audio_refinement = legacy_dependencies.get(
            "should_ignore_long_audio_refinement"
        )
        self._detect_session_music_variant = legacy_dependencies.get(
            "detect_session_music_variant"
        )
        self._build_music_variant_query = legacy_dependencies.get(
            "build_music_variant_query"
        )
        self._search_audio = legacy_dependencies.get("search_audio")
        self._is_explicit_music_rejection = legacy_dependencies.get(
            "is_explicit_music_rejection", lambda _text: False
        )
        self._remember_rejected_candidate = legacy_dependencies.get(
            "remember_rejected_candidate", lambda _session: None
        )
        self._activate_awaiting_clue = legacy_dependencies.get(
            "activate_awaiting_clue", lambda *_args, **_kwargs: None
        )
        self._extract_artist_search_query = legacy_dependencies.get(
            "extract_artist_search_query", lambda _text: None
        )
        self._is_artist_hint = legacy_dependencies.get("is_artist_hint") or (
            lambda _text: False
        )
        self._is_music_status_question = legacy_dependencies.get(
            "is_music_status_question", lambda _text: False
        )
        self._is_short_music_clue = legacy_dependencies.get(
            "is_short_music_clue", lambda _text: False
        )
        self._is_music_refinement = legacy_dependencies.get(
            "is_music_refinement", lambda _text: False
        )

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
        *,
        target_session_id: int | None = None,
        admission_context=None,
        guard_checked: bool = False,
    ) -> bool:
        """Handle one clue explicitly routed to its target session.

        AdmissionContext remains foreground-owned unless its reservation is
        transferred to the new background search.
        """
        try:
            return self._handle_music_refinement(
                chat_id,
                user_text,
                actor_id=actor_id,
                on_admitted=on_admitted,
                target_session_id=target_session_id,
                admission_context=admission_context,
                guard_checked=guard_checked,
            )
        finally:
            if admission_context is not None:
                if admission_context.transferred_to_background:
                    admission_context.release_background(
                        admission_context.request_guard
                    )
                else:
                    admission_context.release(admission_context.request_guard)

    def _handle_music_refinement(
        self,
        chat_id: int,
        user_text: str,
        *,
        actor_id: int,
        on_admitted: Callable[[], None] | None,
        target_session_id: int | None,
        admission_context,
        guard_checked: bool,
    ) -> bool:
        """Process a clue only while its explicit active-input state is valid."""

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

        session = (
            self._current_session(chat_id, target_session_id, actor_id=actor_id)
            if target_session_id is not None
            else self._current_session(chat_id, actor_id=actor_id)
        )
        if session is None:
            return False

        if session.phase == "completed" and self._is_explicit_music_rejection(user_text):
            self._remember_rejected_candidate(session)
            self._activate_awaiting_clue(chat_id, session, send_prompt=True)
            return True

        if session.phase == "audio_candidates" or (
            session.phase == "completed"
            and (session.audio_results or session.candidates)
        ):
            variant = (
                self._detect_session_music_variant(session, user_text)
                if callable(self._detect_session_music_variant)
                else None
            )
            if not variant and len(user_text.split()) <= 5:
                variant = detect_music_variant(user_text)
            artist_query = (
                self._extract_artist_search_query(user_text)
                if callable(self._extract_artist_search_query)
                else None
            )
            if artist_query is None and self._is_artist_hint(user_text):
                artist_query = re.sub(
                    r"\s+по[её]т$",
                    "",
                    re.sub(
                        r"^(?:нет[, ]+|это\s+)",
                        "",
                        user_text.strip(),
                        flags=re.IGNORECASE,
                    ),
                    flags=re.IGNORECASE,
                ).strip(" ,.!?:;—-")
            if variant or artist_query:
                seed_candidates = list(session.candidates or session.audio_results)
                query = (
                    self._build_music_variant_query(
                        list(session.clues),
                        seed_candidates,
                        variant,
                    )
                    if variant and callable(self._build_music_variant_query)
                    else artist_query
                )
                query = str(query or "").strip()
                if not query:
                    return False
                if admission_context is not None:
                    decision = admission_context.reclassify(
                        admission_context.request_guard,
                        target_category="music",
                        content_length=len(user_text or ""),
                    )
                    if not decision.allowed:
                        return True
                    guard_id = admission_context.guard_user_id
                    allowed = True
                elif guard_checked:
                    guard_id = actor_id
                    allowed = True
                else:
                    guard_id, allowed = self._acquire_music_request(
                        chat_id, actor_id, len(user_text)
                    )
                if not allowed:
                    return True
                notify_admitted()
                updated = self._create_session(
                    chat_id,
                    list(session.clues),
                    actor_id=actor_id,
                    mode=session.mode,
                )
                updated.rejected_track_ids = set(session.rejected_track_ids)
                updated.rejected_tracks = set(session.rejected_tracks)
                updated.guard_user_id = guard_id
                if admission_context is not None and admission_context.concurrency_reserved:
                    admission_context.handoff_to_background()
                self._set_session_id(updated.session_id)
                try:
                    if (
                        self._send_session_message(
                            chat_id,
                            updated,
                            "Окей, уточняю поиск...",
                        )
                        is None
                    ):
                        self._release_unowned_session_guard(updated)
                        return True
                except Exception:
                    self._release_unowned_session_guard(updated)
                    raise
                if variant and callable(self._search_audio):
                    self._search_audio(chat_id, updated, query)
                elif updated.mode == "lyrics":
                    self._run_explicit_lyrics_search(chat_id, updated, query)
                else:
                    self._run_lyrics_search(chat_id, updated, query)
                return True

        stripped = user_text.strip()
        is_cancel_request = stripped.casefold() in {"назад", "отмена"}
        if not is_cancel_request and (
            session.phase != "awaiting_clue"
            or session.awaiting_clue_expires_at is None
            or time.monotonic() >= session.awaiting_clue_expires_at
        ):
            return False

        if is_cancel_request:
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
            with session.ui_lock:
                session.phase = "completed"
                session.awaiting_clue_expires_at = None
            return True

        looks_like_non_music = bool(self._looks_like_non_music_request(user_text))
        if (
            not stripped
            or len(stripped.split()) > 8
            or stripped.startswith("/")
            or user_text in self._system_reply_buttons
            or looks_like_non_music
        ):
            # Softly close awaiting_clue on any ordinary/non-music message so
            # it flows straight to the main chat handler instead of staying trapped.
            with session.ui_lock:
                session.phase = "completed"
                session.awaiting_clue_expires_at = None
            return False

        if is_gibberish_or_spam_input(stripped):
            self._send_session_message(
                chat_id,
                session,
                "Напиши название трека или строчку буквами (или нажми «Отменить уточнение»).",
            )
            return True

        clue = self._clean_music_clue(user_text)
        if (
            not clue
            or not any(character.isalnum() for character in clue)
            or is_gibberish_or_spam_input(clue)
        ):
            self._send_session_message(
                chat_id,
                session,
                "Напиши название трека или строчку буквами (или нажми «Отменить уточнение»).",
            )
            return True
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

        if admission_context is not None:
            decision = admission_context.reclassify(
                admission_context.request_guard,
                target_category="music",
                content_length=len(user_text or ""),
            )
            if not decision.allowed:
                return True
            guard_id = admission_context.guard_user_id
            allowed = True
        elif guard_checked:
            guard_id = actor_id
            allowed = True
        else:
            guard_id, allowed = self._acquire_music_request(
                chat_id, actor_id, len(user_text or "")
            )
        if not allowed:
            return True
        notify_admitted()
        new_session = self._create_session(
            chat_id, clues, actor_id=actor_id, mode=session.mode
        )
        new_session.rejected_track_ids = set(session.rejected_track_ids)
        new_session.rejected_tracks = set(session.rejected_tracks)
        new_session.guard_user_id = guard_id
        self._set_session_id(new_session.session_id)
        if admission_context is not None and admission_context.concurrency_reserved:
            admission_context.handoff_to_background()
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
                    "Уточняю поиск…",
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
