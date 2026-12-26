"""Thread-safe, expiring storage for per-user active input modes."""

from __future__ import annotations

import threading
import time
import uuid

from dataclasses import dataclass, field
from typing import Any, Hashable, Mapping


@dataclass(frozen=True, slots=True)
class ModeState:
    """Immutable snapshot of one active input mode."""

    mode: str
    session_id: str
    metadata: Mapping[str, Any] = field(default_factory=dict)


@dataclass(slots=True)
class _ModeEntry:
    mode: str
    session_id: str
    created_at: float
    last_activity: float
    ttl_seconds: float
    sliding: bool
    metadata: dict[str, Any]


class ModeManager:
    """Store scoped active input modes with per-entry expiry semantics.

    peek_state is observational and never extends a TTL. consume_state
    atomically removes and returns a live entry, so only one concurrent
    message can claim a one-shot input mode.
    """

    SUPPORTED_MODES = frozenset({"search", "clue", "lyrics", "popular"})
    DEFAULT_TTL_SECONDS = 30 * 60
    MODE_TTL_SECONDS = {"search": 180, "clue": 180, "lyrics": 180, "popular": 180}

    def __init__(self, ttl_seconds: float = DEFAULT_TTL_SECONDS, clock=time.monotonic):
        if ttl_seconds <= 0:
            raise ValueError("ttl_seconds must be positive")
        self._ttl_seconds = float(ttl_seconds)
        self._custom_ttl_seconds = float(ttl_seconds) != float(self.DEFAULT_TTL_SECONDS)
        self._clock = clock
        self._lock = threading.RLock()
        self._states: dict[Hashable, _ModeEntry] = {}

    @staticmethod
    def _snapshot(entry: _ModeEntry) -> ModeState:
        return ModeState(entry.mode, entry.session_id, dict(entry.metadata))

    @staticmethod
    def _is_expired(entry: _ModeEntry, now: float) -> bool:
        anchor = entry.last_activity if entry.sliding else entry.created_at
        return now - anchor >= entry.ttl_seconds

    def _purge_expired(self, now: float) -> None:
        expired = [key for key, entry in self._states.items() if self._is_expired(entry, now)]
        for key in expired:
            self._states.pop(key, None)

    def _live_entry(self, key: Hashable, *, touch: bool) -> _ModeEntry | None:
        entry = self._states.get(key)
        if entry is None:
            return None
        now = self._clock()
        if self._is_expired(entry, now):
            self._states.pop(key, None)
            return None
        if touch and entry.sliding:
            entry.last_activity = now
        return entry

    def set(self, chat_id: Hashable, mode: str, *, ttl_seconds: float | None = None,
            sliding: bool = True, metadata: Mapping[str, Any] | None = None) -> str:
        """Set an active mode and return its unique generation identifier."""
        if mode not in self.SUPPORTED_MODES:
            raise ValueError(f"Unsupported interaction mode: {mode}")
        default_ttl = (
            self._ttl_seconds
            if self._custom_ttl_seconds
            else self.MODE_TTL_SECONDS.get(mode, self._ttl_seconds)
        )
        ttl = float(ttl_seconds) if ttl_seconds is not None else float(default_ttl)
        if ttl <= 0:
            raise ValueError("ttl_seconds must be positive")
        session_id = uuid.uuid4().hex[:8]
        with self._lock:
            now = self._clock()
            self._purge_expired(now)
            self._states[chat_id] = _ModeEntry(mode, session_id, now, now, ttl, bool(sliding), dict(metadata or {}))
        return session_id

    def peek_state(self, chat_id: Hashable) -> ModeState | None:
        """Return a live immutable state snapshot without extending its TTL."""
        with self._lock:
            entry = self._live_entry(chat_id, touch=False)
            return self._snapshot(entry) if entry is not None else None

    def consume_state(self, chat_id: Hashable, *, expected_session_id: str | None = None) -> ModeState | None:
        """Atomically claim and remove a live mode, optionally by generation."""
        with self._lock:
            entry = self._live_entry(chat_id, touch=False)
            if entry is None or (expected_session_id is not None and entry.session_id != expected_session_id):
                return None
            self._states.pop(chat_id, None)
            return self._snapshot(entry)

    def get(self, chat_id: Hashable, default=None):
        """Return the active mode, refreshing only sliding entries."""
        with self._lock:
            entry = self._live_entry(chat_id, touch=True)
            return entry.mode if entry is not None else default

    def get_session_id(self, chat_id: Hashable) -> str | None:
        """Return the active mode generation identifier, if present."""
        with self._lock:
            entry = self._live_entry(chat_id, touch=True)
            return entry.session_id if entry is not None else None

    def pop(self, chat_id: Hashable, default=None):
        """Remove a mode and return its previous mode name."""
        state = self.consume_state(chat_id)
        return state.mode if state is not None else default

    def pop_chat(self, chat_id: int) -> int:
        """Remove every scoped mode belonging to a chat."""
        with self._lock:
            keys = [key for key in self._states if key == chat_id or (isinstance(key, tuple) and len(key) >= 1 and key[0] == chat_id)]
            for key in keys:
                self._states.pop(key, None)
            return len(keys)

    def clear(self) -> None:
        """Remove all tracked input modes."""
        with self._lock:
            self._states.clear()

    def __setitem__(self, chat_id: Hashable, mode: str) -> None:
        self.set(chat_id, mode)

    def __getitem__(self, chat_id: Hashable) -> str:
        value = self.get(chat_id)
        if value is None:
            raise KeyError(chat_id)
        return value

    def __contains__(self, chat_id: Hashable) -> bool:
        return self.peek_state(chat_id) is not None

    def __len__(self) -> int:
        with self._lock:
            self._purge_expired(self._clock())
            return len(self._states)