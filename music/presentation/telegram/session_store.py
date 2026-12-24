"""Thread-safe session registry with compare-and-swap phase transitions."""

from __future__ import annotations

import itertools
import threading
import time
from collections.abc import Callable
from typing import Generic, Protocol, TypeVar

from music.domain.session_fsm import (
    MusicSessionPhase,
    validate_transition,
)


class SessionLike(Protocol):
    """Minimal mutable session contract required by the store."""

    session_id: int
    owner_id: int | None
    phase: MusicSessionPhase
    cancel_event: threading.Event
    attempt_token: int
    last_activity: float
    results_message_id: int | None


SessionT = TypeVar("SessionT", bound=SessionLike)


class SessionStore(Generic[SessionT]):
    """Own session identity, metadata locking, CAS transitions and expiration.

    The store never performs Telegram I/O and never acquires a session upload
    lock. Callers must perform network operations after a store method returns.
    """

    def __init__(
        self,
        *,
        session_key: Callable[[int, int | None], tuple[int, int]],
        anonymous_key_offset: int = 1 << 62,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.sessions: dict[tuple[int, int], SessionT] = {}
        self.lock = threading.RLock()
        self._session_key = session_key
        self._anonymous_key_offset = anonymous_key_offset
        self._clock = clock
        self._ids = itertools.count(1)

    def storage_key(self, chat_id: int, session: SessionT) -> tuple[int, int]:
        """Return the owner-scoped key used to register this session."""
        owner_id = getattr(session, "owner_id", None)
        if (
            isinstance(owner_id, int)
            and not isinstance(owner_id, bool)
            and owner_id > 0
        ):
            return self._session_key(chat_id, owner_id)
        return chat_id, self._anonymous_key_offset + int(getattr(session, "session_id"))

    def create(
        self,
        chat_id: int,
        factory: Callable[[int], SessionT],
        *,
        actor_id: int | None = None,
    ) -> tuple[SessionT, SessionT | None]:
        """Atomically install a new session and return the replaced session."""
        session_id = next(self._ids)
        session = factory(session_id)
        key = self.storage_key(chat_id, session)
        with self.lock:
            previous = self.sessions.get(key)
            if previous is not None:
                previous.cancel_event.set()
                previous.phase = MusicSessionPhase.CANCELLED
                previous.attempt_token += 1
            self.sessions[key] = session
        return session, previous

    def get_current(
        self,
        chat_id: int,
        *,
        actor_id: int | None = None,
        session_id: int | None = None,
    ) -> SessionT | None:
        """Return a live session matching both owner and optional session ID."""
        if session_id is not None and (
            not isinstance(session_id, int)
            or isinstance(session_id, bool)
            or session_id <= 0
        ):
            return None
        if actor_id is not None and (
            not isinstance(actor_id, int) or isinstance(actor_id, bool) or actor_id <= 0
        ):
            return None
        with self.lock:
            if session_id is not None:
                matches = [
                    session
                    for (saved_chat, _), session in self.sessions.items()
                    if saved_chat == chat_id and session.session_id == session_id
                ]
                if len(matches) != 1:
                    return None
                session = matches[0]
                if actor_id is not None and (
                    not isinstance(session.owner_id, int)
                    or isinstance(session.owner_id, bool)
                    or session.owner_id <= 0
                    or session.owner_id != actor_id
                ):
                    return None
            elif actor_id is not None:
                if (
                    not isinstance(actor_id, int)
                    or isinstance(actor_id, bool)
                    or actor_id <= 0
                ):
                    return None
                session = self.sessions.get(self._session_key(chat_id, actor_id))
                if session is not None and (
                    not isinstance(session.owner_id, int)
                    or isinstance(session.owner_id, bool)
                    or session.owner_id != actor_id
                ):
                    return None
            else:
                matches = [
                    value
                    for (saved_chat, _), value in self.sessions.items()
                    if saved_chat == chat_id
                ]
                if len(matches) != 1:
                    return None
                session = matches[0]
            if session is None or session.cancel_event.is_set():
                return None
            return session

    def transition(
        self,
        chat_id: int,
        session: SessionT,
        expected_phase: MusicSessionPhase | str,
        target_phase: MusicSessionPhase | str,
        *,
        expected_message_id: int | None = None,
        require_message_match: bool = False,
    ) -> int | None:
        """Atomically compare and transition; return a fresh attempt token."""
        source, destination = validate_transition(expected_phase, target_phase)
        key = self.storage_key(chat_id, session)
        with self.lock:
            if self.sessions.get(key) is not session or session.cancel_event.is_set():
                return None
            if MusicSessionPhase(session.phase) is not source:
                return None
            if (
                require_message_match
                and session.results_message_id != expected_message_id
            ):
                return None
            session.phase = destination
            session.attempt_token += 1
            session.last_activity = self._clock()
            return session.attempt_token

    def rollback_transition(
        self,
        chat_id: int,
        session: SessionT,
        *,
        attempt_token: int,
        expected_phase: MusicSessionPhase | str,
        restore_phase: MusicSessionPhase | str,
    ) -> bool:
        """Roll back only the exact transition attempt that still owns the phase."""
        source, destination = validate_transition(restore_phase, expected_phase)
        key = self.storage_key(chat_id, session)
        with self.lock:
            if (
                self.sessions.get(key) is not session
                or session.cancel_event.is_set()
                or session.attempt_token != attempt_token
                or MusicSessionPhase(session.phase) is not destination
            ):
                return False
            session.phase = source
            session.last_activity = self._clock()
            return True

    def cancel_if_current(self, chat_id: int, session: SessionT) -> bool:
        """Invalidate and remove the exact current session without waiting on uploads."""
        key = self.storage_key(chat_id, session)
        with self.lock:
            if self.sessions.get(key) is not session:
                return False
            self.sessions.pop(key, None)
            session.cancel_event.set()
            session.phase = MusicSessionPhase.CANCELLED
            session.attempt_token += 1
            return True

    def expire_stale(self, ttl_seconds: float) -> list[SessionT]:
        """Remove stale sessions atomically; cleanup is deliberately left to callers."""
        if ttl_seconds <= 0:
            raise ValueError("ttl_seconds must be positive")
        now = self._clock()
        expired: list[SessionT] = []
        with self.lock:
            for key, session in tuple(self.sessions.items()):
                if now - session.last_activity < ttl_seconds:
                    continue
                self.sessions.pop(key, None)
                session.cancel_event.set()
                session.phase = MusicSessionPhase.EXPIRED
                session.attempt_token += 1
                expired.append(session)
        return expired

    def snapshot(self) -> tuple[SessionT, ...]:
        """Return an immutable snapshot of currently registered sessions."""
        with self.lock:
            return tuple(self.sessions.values())
