"""Lifecycle and identity management for Telegram music search sessions."""

from __future__ import annotations

import logging
import threading
import time
from collections.abc import Callable

from music.presentation.telegram.session import MusicSearchSession
from music.presentation.telegram.session_store import SessionStore


class MusicSessionManager:
    """Own the shared session registry and its lifecycle invariants.

    The manager deliberately receives Telegram/UI cleanup as callbacks. It owns
    session identity, TTL, cancellation and replacement, while presentation
    remains responsible for deleting messages and screens.
    """

    def __init__(
        self,
        *,
        music_pending,
        music_task_queue,
        release_unowned_session_guard: Callable[[MusicSearchSession], None],
        bind_session_context: Callable[[int, MusicSearchSession], None],
        delete_session_messages: Callable[..., None],
        delete_music_screen: Callable[..., None],
        prune_ui_state: Callable[[float | None], None],
        session_ttl_seconds: float,
        anonymous_session_key_offset: int,
        logger: logging.Logger,
        lock: threading.RLock | None = None,
    ) -> None:
        self.store: SessionStore[MusicSearchSession] = SessionStore(
            session_key=self.session_key,
            anonymous_key_offset=anonymous_session_key_offset,
        )
        self.sessions: dict[tuple[int, int], MusicSearchSession] = self.store.sessions
        self.lock = lock if lock is not None else self.store.lock
        if lock is not None:
            self.store.lock = lock
        self._music_pending = music_pending
        self._music_task_queue = music_task_queue
        self._release_unowned_session_guard = release_unowned_session_guard
        self._bind_session_context = bind_session_context
        self._delete_session_messages = delete_session_messages
        self._delete_music_screen = delete_music_screen
        self._prune_ui_state = prune_ui_state
        self._session_ttl_seconds = session_ttl_seconds
        self._anonymous_session_key_offset = anonymous_session_key_offset
        self._logger = logger

    @staticmethod
    def session_key(chat_id: int, actor_id: int | None) -> tuple[int, int]:
        """Return the stable named-user key or the anonymous chat scope."""
        valid_actor = (
            isinstance(actor_id, int)
            and not isinstance(actor_id, bool)
            and actor_id > 0
        )
        return chat_id, actor_id if valid_actor else 0

    def session_storage_key(
        self,
        chat_id: int,
        session: MusicSearchSession,
    ) -> tuple[int, int]:
        """Return a storage key that isolates anonymous sessions by session ID."""
        owner_id = session.owner_id
        if (
            isinstance(owner_id, int)
            and not isinstance(owner_id, bool)
            and owner_id > 0
        ):
            return self.session_key(chat_id, owner_id)
        # Anonymous operations must not share a mutable chat-level session.
        return chat_id, self._anonymous_session_key_offset + session.session_id

    def _clear_clue_mode_for_session(
        self,
        chat_id: int,
        session: MusicSearchSession,
    ) -> None:
        """Clear only the explicit clue prompt that targets this session."""
        scope_key = self.session_key(chat_id, session.owner_id)
        peek_state = getattr(self._music_pending, "peek_state", None)
        consume_state = getattr(self._music_pending, "consume_state", None)
        if callable(peek_state) and callable(consume_state):
            state = peek_state(scope_key)
            if (
                state is not None
                and state.mode == "clue"
                and state.metadata.get("target_session_id")
                == session.session_id
            ):
                consume_state(
                    scope_key,
                    expected_session_id=state.session_id,
                )
            return

        # Legacy mapping implementations have no target metadata. Restrict
        # cleanup to their clue mode instead of deleting an unrelated prompt.
        try:
            mode = self._music_pending.get(scope_key)
        except AttributeError:
            return
        if mode in {"clue", "music"}:
            # Legacy "music" entries represented the background session itself;
            # unlike search/lyrics prompts, they become stale with that session.
            self._music_pending.pop(scope_key, None)

    def current_session(
        self,
        chat_id: int,
        session_id: int | None = None,
        actor_id: int | None = None,
    ) -> MusicSearchSession | None:
        """Resolve an owned session and perform its TTL/cancellation cleanup."""
        expired_key = None
        expired_session = None
        with self.lock:
            if actor_id is not None and (
                not isinstance(actor_id, int)
                or isinstance(actor_id, bool)
                or actor_id <= 0
            ):
                return None
            session = self.store.get_current(
                chat_id,
                session_id=session_id,
                actor_id=actor_id,
            )
            if session is None:
                return None
            key = self.session_storage_key(chat_id, session)

            if session is None or session.cancel_event.is_set():
                return None

            now = time.monotonic()
            if (
                session.phase == "awaiting_clue"
                and session.awaiting_clue_expires_at is not None
                and now >= session.awaiting_clue_expires_at
            ):
                session.phase = "completed"
                session.awaiting_clue_expires_at = None
                self._logger.info(
                    "[MUSIC][SESSION][CLUE_WINDOW_EXPIRED] trace_id=%s chat=%s user=%s search=%s",
                    session.trace_id,
                    chat_id,
                    session.owner_id,
                    session.session_id,
                )
            if now - session.last_activity >= self._session_ttl_seconds:
                self.sessions.pop(key, None)
                session.cancel_event.set()
                session.phase = "expired"
                session.attempt_token += 1
                self._release_unowned_session_guard(session)
                self._clear_clue_mode_for_session(chat_id, session)
                expired_key, expired_session = key, session
            else:
                session.last_activity = now
                self._bind_session_context(chat_id, session)
                return session

        if expired_key is not None and expired_session is not None:
            self._music_task_queue.cancel_session(expired_session)
            self._delete_session_messages(chat_id, expired_session)
            self._delete_music_screen(
                chat_id,
                actor_id=expired_session.owner_id or 0,
                preserve_active_session=True,
                preserve_lyrics_page_markup=True,
            )
            self._logger.info(
                "Музыкальная сессия истекла по бездействию. Чат: %s, поиск: %s.",
                chat_id,
                expired_session.session_id,
            )
        return None

    def is_current(self, chat_id: int, session: MusicSearchSession) -> bool:
        """Return whether the exact session is still current and accessible."""
        owner_id = session.owner_id
        valid_owner = (
            isinstance(owner_id, int)
            and not isinstance(owner_id, bool)
            and owner_id > 0
        )
        return (
            self.current_session(
                chat_id,
                session.session_id,
                actor_id=owner_id if valid_owner else None,
            )
            is session
        )

    def cancel_if_current(
        self,
        chat_id: int,
        session: MusicSearchSession,
    ) -> bool:
        """Cancel only the exact session that still owns this user's slot."""
        with self.lock:
            if not self.store.cancel_if_current(chat_id, session):
                return False
            self._release_unowned_session_guard(session)
            self._clear_clue_mode_for_session(chat_id, session)
        self._music_task_queue.cancel_session(session)
        self._delete_session_messages(chat_id, session, full_ui=True)
        self._delete_music_screen(
            chat_id,
            actor_id=session.owner_id,
            preserve_active_session=True,
            preserve_lyrics_page_markup=True,
        )
        return True

    def create_session(
        self,
        chat_id: int,
        clues: list[str],
        actor_id: int | None = None,
        *,
        mode: str = "search",
        trace_id: str = "-",
    ) -> MusicSearchSession:
        """Create a session, invalidating only the matching user's previous work."""
        expired_sessions = []
        now = time.monotonic()
        with self.lock:
            for saved_key, saved_session in tuple(self.sessions.items()):
                if now - saved_session.last_activity >= self._session_ttl_seconds:
                    self.sessions.pop(saved_key, None)
                    saved_session.cancel_event.set()
                    saved_session.phase = "expired"
                    saved_session.attempt_token += 1
                    self._release_unowned_session_guard(saved_session)
                    self._clear_clue_mode_for_session(
                        saved_key[0],
                        saved_session,
                    )
                    expired_sessions.append((saved_key, saved_session))

            session, previous = self.store.create(
                chat_id,
                lambda session_id: MusicSearchSession(
                    session_id=session_id,
                    cancel_event=threading.Event(),
                    clues=clues[-5:],
                    owner_id=actor_id,
                    trace_id=trace_id,
                    mode=mode,
                ),
                actor_id=actor_id,
            )
            if previous is not None:
                self._release_unowned_session_guard(previous)
                self._clear_clue_mode_for_session(chat_id, previous)

        if previous is not None:
            self._music_task_queue.cancel_session(previous)
            self._delete_session_messages(chat_id, previous)
        for expired_key, expired_session in expired_sessions:
            self._music_task_queue.cancel_session(expired_session)
            self._delete_session_messages(expired_key[0], expired_session)
            # Anonymous session keys include a private offset and session ID;
            # UI screens still use the shared anonymous actor key (0).
            self._delete_music_screen(
                expired_key[0],
                actor_id=expired_session.owner_id or 0,
                preserve_active_session=True,
                preserve_lyrics_page_markup=True,
            )
        self._prune_ui_state(now)
        return session
