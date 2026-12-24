"""Per-user Telegram music screen lifecycle and bounded state cache."""

from __future__ import annotations

import logging
import threading
import time
from contextlib import contextmanager
from collections import OrderedDict
from collections.abc import Callable


logger = logging.getLogger("music.search")


class MusicScreenManager:
    """Owns temporary music screens while sharing the handler session lock."""

    def __init__(
        self,
        bot,
        lock,
        session_key: Callable[[int, int | None], tuple[int, int]],
        message_renderer,
        *,
        ttl_seconds: float,
        max_screens: int,
        sessions: dict | None = None,
    ) -> None:
        self.bot = bot
        self.lock = lock
        self.session_key = session_key
        self.message_renderer = message_renderer
        self.sessions = sessions if sessions is not None else {}
        self.ttl_seconds = ttl_seconds
        self.max_screens = max_screens
        self.messages: dict[tuple[int, int], int] = {}
        self.states: dict[tuple[int, int], str] = {}
        self.access: OrderedDict[tuple[int, int], float] = OrderedDict()
        self._operation_locks: dict[tuple[int, int], tuple[threading.RLock, int]] = {}

    @contextmanager
    def _screen_operation(self, key):
        """Serialize network and state changes for one user's screen only."""
        with self.lock:
            entry = self._operation_locks.get(key)
            if entry is None:
                operation_lock = threading.RLock()
                references = 0
            else:
                operation_lock, references = entry
            self._operation_locks[key] = (operation_lock, references + 1)
        operation_lock.acquire()
        try:
            yield
        finally:
            operation_lock.release()
            with self.lock:
                current = self._operation_locks.get(key)
                if current is not None and current[0] is operation_lock:
                    if current[1] <= 1:
                        self._operation_locks.pop(key, None)
                    else:
                        self._operation_locks[key] = (operation_lock, current[1] - 1)

    def _cleanup(self, entries) -> None:
        for (chat_id, _actor_id), message_id, state in entries:
            if message_id is None:
                continue
            try:
                if state == "lyrics_page":
                    self.bot.edit_message_reply_markup(
                        chat_id=chat_id,
                        message_id=message_id,
                        reply_markup=None,
                    )
                else:
                    self.bot.delete_message(chat_id, message_id)
            except Exception:
                logger.debug(
                    "Не удалось очистить устаревший музыкальный экран. Чат: %s.",
                    chat_id,
                    exc_info=True,
                )

    def prune(self, now: float | None = None) -> None:
        """Expire inactive screens without racing an in-flight screen replacement."""
        current = time.monotonic() if now is None else now
        with self.lock:
            expired_keys = tuple(
                key
                for key, accessed_at in self.access.items()
                if current - accessed_at >= self.ttl_seconds
            )

        for key in expired_keys:
            with self._screen_operation(key):
                with self.lock:
                    accessed_at = self.access.get(key)
                    if accessed_at is None or current - accessed_at < self.ttl_seconds:
                        continue
                    removed = (
                        key,
                        self.messages.pop(key, None),
                        self.states.pop(key, None),
                    )
                    self.access.pop(key, None)
                self._cleanup([removed])

        while True:
            with self.lock:
                if len(self.access) <= max(1, self.max_screens):
                    return
                oldest_key = next(iter(self.access))
            with self._screen_operation(oldest_key):
                with self.lock:
                    if (
                        len(self.access) <= max(1, self.max_screens)
                        or not self.access
                        or next(iter(self.access)) != oldest_key
                    ):
                        continue
                    removed = (
                        oldest_key,
                        self.messages.pop(oldest_key, None),
                        self.states.pop(oldest_key, None),
                    )
                    self.access.pop(oldest_key, None)
                self._cleanup([removed])

    def show(
        self,
        chat_id: int,
        text: str,
        reply_markup,
        state: str,
        message_id: int | None = None,
        actor_id: int | None = None,
    ) -> None:
        """Replace this user's temporary screen as one serialized operation."""
        self.prune()
        key = self.session_key(chat_id, actor_id)
        with self._screen_operation(key):
            with self.lock:
                current_id = self.messages.get(key)
                previous_id = message_id or current_id
                current_is_lyrics = self.states.get(key) == "lyrics_page"
                previous_is_lyrics = current_is_lyrics and current_id == previous_id
                orphaned_lyrics_id = (
                    current_id
                    if current_is_lyrics and current_id != previous_id
                    else None
                )
                if (
                    previous_id is not None
                    and not previous_is_lyrics
                    and current_id == previous_id
                ):
                    # Invalidate the old callback owner before the network
                    # replacement begins; a late callback must not act on a
                    # message that has already been removed.
                    self.messages.pop(key, None)
                    self.states.pop(key, None)
                    self.access.pop(key, None)
            if orphaned_lyrics_id is not None:
                try:
                    self.bot.edit_message_reply_markup(
                        chat_id=chat_id,
                        message_id=orphaned_lyrics_id,
                        reply_markup=None,
                    )
                except Exception:
                    logger.debug(
                        "Не удалось очистить клавиатуру предыдущего текста песен. Чат: %s.",
                        chat_id,
                        exc_info=True,
                    )

            if previous_id is not None:
                try:
                    if previous_is_lyrics:
                        self.bot.edit_message_reply_markup(
                            chat_id=chat_id,
                            message_id=previous_id,
                            reply_markup=None,
                        )
                    else:
                        self.bot.delete_message(chat_id, previous_id)
                except Exception:
                    logger.debug(
                        "Не удалось очистить предыдущее музыкальное сообщение. Чат: %s.",
                        chat_id,
                        exc_info=True,
                    )

            sent_messages = self.message_renderer(self.bot).send(
                chat_id,
                text,
                reply_markup=reply_markup,
                markdown=False,
            )
            if not sent_messages:
                if previous_id is not None and not previous_is_lyrics:
                    with self.lock:
                        if self.messages.get(key) == previous_id:
                            self.messages.pop(key, None)
                            self.states.pop(key, None)
                            self.access.pop(key, None)
                return
            with self.lock:
                self.messages[key] = sent_messages[-1].message_id
                self.states[key] = state
                self.access[key] = time.monotonic()
                self.access.move_to_end(key)
        self.prune()

    def _has_active_session(self, key: tuple[int, int]) -> bool:
        """Check whether a current session still owns this screen's scope."""
        chat_id, screen_actor_id = key
        for (session_chat_id, _storage_actor_id), session in self.sessions.items():
            if session_chat_id != chat_id:
                continue
            owner_id = getattr(session, "owner_id", None)
            owner_is_named = (
                isinstance(owner_id, int)
                and not isinstance(owner_id, bool)
                and owner_id > 0
            )
            if screen_actor_id > 0 and owner_id != screen_actor_id:
                continue
            if screen_actor_id == 0 and owner_is_named:
                continue
            cancel_event = getattr(session, "cancel_event", None)
            if cancel_event is None or not cancel_event.is_set():
                return True
        return False

    def delete(
        self,
        chat_id: int,
        actor_id: int | None = None,
        *,
        preserve_active_session: bool = False,
        preserve_lyrics_page_markup: bool = False,
    ) -> None:
        """Remove screens unless a replacement session or lyrics page owns them."""
        if actor_id is None:
            with self.lock:
                keys = tuple(
                    dict.fromkeys(
                        key
                        for key in (
                            *self.messages.keys(),
                            *self.states.keys(),
                            *self.access.keys(),
                            *self._operation_locks.keys(),
                        )
                        if key[0] == chat_id
                    )
                )
        else:
            keys = (self.session_key(chat_id, actor_id),)

        for key in keys:
            with self._screen_operation(key):
                with self.lock:
                    # Session registry and screen state share this lock, so a
                    # replacement cannot appear between the ownership check and removal.
                    if preserve_active_session and self._has_active_session(key):
                        continue
                    if (
                        preserve_lyrics_page_markup
                        and self.states.get(key) == "lyrics_page"
                    ):
                        continue
                    removed = (
                        key,
                        self.messages.pop(key, None),
                        self.states.pop(key, None),
                    )
                    self.access.pop(key, None)
                _removed_key, message_id, state = removed
                if message_id is None:
                    continue
                try:
                    if state == "lyrics_page" and not preserve_lyrics_page_markup:
                        self.bot.edit_message_reply_markup(
                            chat_id=chat_id,
                            message_id=message_id,
                            reply_markup=None,
                        )
                    else:
                        self.bot.delete_message(chat_id, message_id)
                except Exception:
                    logger.debug(
                        "Не удалось очистить временный музыкальный экран. Чат: %s.",
                        chat_id,
                        exc_info=True,
                    )
