"""Atomic, bounded state for per-user popular-artist Telegram flows."""

from __future__ import annotations

import itertools
import threading
import time
from dataclasses import dataclass, field
from typing import Any

from music.domain.session_fsm import MusicSessionPhase


@dataclass(slots=True)
class PopularScopeState:
    """All mutable state owned by one chat/user Top-10 interaction."""

    phase: MusicSessionPhase = MusicSessionPhase.INIT
    generation: int = 0
    awaiting_input: bool = False
    query: str | None = None
    result: Any | None = None
    prompt_message_id: int | None = None
    last_activity: float = 0.0
    cancel_event: threading.Event = field(
        default_factory=threading.Event,
        repr=False,
        compare=False,
    )


class PopularArtistStateStore:
    """Serialize Top-10 state transitions with one dictionary and one lock."""

    def __init__(self, *, ttl_seconds: float, max_entries: int) -> None:
        if ttl_seconds <= 0 or max_entries < 1:
            raise ValueError("ttl_seconds and max_entries must be positive")
        self.ttl_seconds = float(ttl_seconds)
        self.max_entries = int(max_entries)
        self.scopes: dict[tuple[int, int], PopularScopeState] = {}
        self.lock = threading.RLock()
        self.generation_counter = itertools.count(1)
        self._last_prune_at = 0.0
        self._prune_interval = min(60.0, max(1.0, self.ttl_seconds / 10.0))

    @staticmethod
    def scope_key(chat_id: int, actor_id: int | None) -> tuple[int, int]:
        """Return a stable chat/actor key, isolating anonymous chat state."""
        valid_actor = (
            isinstance(actor_id, int)
            and not isinstance(actor_id, bool)
            and actor_id > 0
        )
        return chat_id, actor_id if valid_actor else 0

    def _prune_locked(self, now: float, *, force: bool = False) -> None:
        if not force and now - self._last_prune_at < self._prune_interval:
            if len(self.scopes) <= self.max_entries:
                return
        self._last_prune_at = now
        expired = [
            key
            for key, state in self.scopes.items()
            if now - state.last_activity >= self.ttl_seconds
        ]
        for key in expired:
            state = self.scopes.pop(key, None)
            if state is not None:
                state.cancel_event.set()
        excess = len(self.scopes) - self.max_entries
        if excess > 0:
            oldest = sorted(
                self.scopes,
                key=lambda key: self.scopes[key].last_activity,
            )[:excess]
            for key in oldest:
                state = self.scopes.pop(key, None)
                if state is not None:
                    state.cancel_event.set()

    def prune(self, now: float | None = None) -> None:
        """Remove expired and excess scopes using the supplied monotonic time."""
        with self.lock:
            self._prune_locked(time.monotonic() if now is None else now)

    def touch(self, scope_key: tuple[int, int]) -> None:
        """Refresh one scope's TTL without creating missing state."""
        now = time.monotonic()
        with self.lock:
            state = self.scopes.get(scope_key)
            if state is not None:
                state.last_activity = now
            self._prune_locked(now)

    def remove_scope_state(self, scope_key: tuple[int, int]) -> None:
        """Remove all state for one chat/actor scope."""
        with self.lock:
            state = self.scopes.pop(scope_key, None)
            if state is not None:
                state.cancel_event.set()

    def get_scope(self, scope_key, generation: int | None = None):
        """Return the canonical worker state while it still owns the generation."""
        with self.lock:
            state = self.scopes.get(scope_key)
            if state is None or (
                generation is not None and state.generation != generation
            ):
                return None
            return state

    def scopes_for_chat(self, chat_id: int):
        """Return canonical states belonging to one chat for queue cancellation."""
        with self.lock:
            return tuple(
                state for key, state in self.scopes.items() if key[0] == chat_id
            )

    def all_scopes(self):
        """Return canonical states for bounded queue cancellation."""
        with self.lock:
            return tuple(self.scopes.values())

    def generation(self, scope_key, default=None):
        """Return the current generation without exposing a mutable mapping."""
        with self.lock:
            state = self.scopes.get(scope_key)
            return default if state is None else state.generation

    def result(self, scope_key):
        """Return the current result for one scope."""
        with self.lock:
            state = self.scopes.get(scope_key)
            return None if state is None else state.result

    def clear_prompt_message(self, scope_key, generation: int | None = None):
        """Clear a prompt id only while the requested generation remains current."""
        with self.lock:
            state = self.scopes.get(scope_key)
            if state is None or (
                generation is not None and state.generation != generation
            ):
                return False
            state.prompt_message_id = None
            state.last_activity = time.monotonic()
            return True

    def is_waiting(self, chat_id: int, actor_id: int | None) -> bool:
        """Return whether this actor has an unexpired artist prompt."""
        if not isinstance(actor_id, int) or isinstance(actor_id, bool) or actor_id <= 0:
            return False
        key = self.scope_key(chat_id, actor_id)
        now = time.monotonic()
        with self.lock:
            state = self.scopes.get(key)
            if state is None:
                return False
            if now - state.last_activity >= self.ttl_seconds:
                # Expiration must cancel any provider work still holding this
                # state; dropping the scope alone only prevents UI publication.
                state.cancel_event.set()
                self.scopes.pop(key, None)
                return False
            return state.awaiting_input and state.phase is MusicSessionPhase.POPULAR_AWAITING_ARTIST

    def begin_prompt_with_generation(
        self, chat_id: int, actor_id: int | None
    ) -> tuple[tuple[int, int], int]:
        """Create a fresh prompt generation and invalidate prior callbacks."""
        key = self.scope_key(chat_id, actor_id)
        now = time.monotonic()
        with self.lock:
            previous = self.scopes.get(key)
            if previous is not None:
                previous.cancel_event.set()
            generation = next(self.generation_counter)
            self.scopes[key] = PopularScopeState(
                phase=MusicSessionPhase.POPULAR_AWAITING_ARTIST,
                generation=generation,
                awaiting_input=True,
                last_activity=now,
            )
            self._prune_locked(now, force=len(self.scopes) > self.max_entries)
            return key, generation

    def begin_prompt(self, chat_id: int, actor_id: int | None):
        """Compatibility entry point returning the new scope and generation."""
        return self.begin_prompt_with_generation(chat_id, actor_id)

    def attach_prompt_message(self, scope_key, generation: int, message_id: int) -> bool:
        """Attach the prompt message only while its generation is current."""
        with self.lock:
            state = self.scopes.get(scope_key)
            if state is None or state.generation != generation:
                return False
            state.prompt_message_id = message_id
            state.last_activity = time.monotonic()
            return True

    def claim_prompt_for_search(self, scope_key, query: str):
        """Atomically consume the prompt and move its scope into provider search."""
        now = time.monotonic()
        with self.lock:
            state = self.scopes.get(scope_key)
            if (
                state is None
                or not state.awaiting_input
                or state.phase is not MusicSessionPhase.POPULAR_AWAITING_ARTIST
            ):
                return None
            state.awaiting_input = False
            state.phase = MusicSessionPhase.POPULAR_FETCHING
            state.query = query
            prompt_id = state.prompt_message_id
            state.prompt_message_id = None
            state.last_activity = now
            self._prune_locked(now)
            return state.generation, prompt_id

    def rollback_prompt_claim(self, scope_key, generation: int, prompt_message_id):
        """Restore a prompt after a failed handoff if its generation is current."""
        with self.lock:
            state = self.scopes.get(scope_key)
            if state is None or state.generation != generation:
                return False
            state.phase = MusicSessionPhase.POPULAR_AWAITING_ARTIST
            state.awaiting_input = True
            state.prompt_message_id = prompt_message_id
            state.last_activity = time.monotonic()
            return True

    def begin_retry(self, scope_key, generation: int):
        """Claim a retry for the current failed search generation."""
        with self.lock:
            state = self.scopes.get(scope_key)
            if state is None or state.generation != generation or not state.query:
                return None
            if state.phase is not MusicSessionPhase.POPULAR_AWAITING_ARTIST:
                return None
            state.phase = MusicSessionPhase.POPULAR_FETCHING
            state.awaiting_input = False
            state.last_activity = time.monotonic()
            return state.query

    def complete_search(self, scope_key, generation: int, result: Any) -> bool:
        """Publish results only if the completing worker still owns the scope."""
        with self.lock:
            state = self.scopes.get(scope_key)
            if state is None or state.generation != generation:
                return False
            state.result = result
            state.phase = MusicSessionPhase.POPULAR_LIST
            state.awaiting_input = False
            state.last_activity = time.monotonic()
            return True

    def fail_search(self, scope_key, generation: int) -> bool:
        """Move a current failed search back to the retryable prompt phase."""
        with self.lock:
            state = self.scopes.get(scope_key)
            if state is None or state.generation != generation:
                return False
            state.phase = MusicSessionPhase.POPULAR_AWAITING_ARTIST
            state.awaiting_input = False
            state.result = None
            state.last_activity = time.monotonic()
            return True
    def snapshot(self, scope_key, generation: int | None = None):
        """Return an isolated state snapshot, optionally generation-checked."""
        with self.lock:
            state = self.scopes.get(scope_key)
            if state is None or (generation is not None and state.generation != generation):
                return None
            return PopularScopeState(
                phase=state.phase,
                generation=state.generation,
                awaiting_input=state.awaiting_input,
                query=state.query,
                result=state.result,
                prompt_message_id=state.prompt_message_id,
                last_activity=state.last_activity,
                cancel_event=state.cancel_event,
            )

    def cancel_scope(self, scope_key: tuple[int, int]) -> int:
        """Invalidate a scope once and preserve its cancellation generation."""
        with self.lock:
            state = self.scopes.get(scope_key)
            if state is None:
                return 0
            if (
                state.phase is MusicSessionPhase.CANCELLED
                and not state.awaiting_input
                and state.query is None
                and state.result is None
                and state.prompt_message_id is None
            ):
                return state.generation
            state.cancel_event.set()
            generation = next(self.generation_counter)
            state.phase = MusicSessionPhase.CANCELLED
            state.generation = generation
            state.awaiting_input = False
            state.query = None
            state.result = None
            state.prompt_message_id = None
            state.last_activity = time.monotonic()
            return generation

    def invalidate_chat(self, chat_id: int, actor_id: int | None = None) -> int:
        """Invalidate all actors in a chat, or only the selected actor."""
        owner = self.scope_key(chat_id, actor_id)[1] if actor_id is not None else None
        with self.lock:
            keys = [
                key for key in self.scopes
                if key[0] == chat_id and (owner is None or key[1] == owner)
            ]
            for key in keys:
                self.cancel_scope(key)
            return len(keys)

    def invalidate_all(self) -> int:
        """Invalidate every tracked scope and return the number affected."""
        with self.lock:
            keys = tuple(self.scopes)
            for key in keys:
                self.cancel_scope(key)
            return len(keys)
