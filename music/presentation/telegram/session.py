"""Data model for one cancellable Telegram music-search session."""

import threading
import time
from dataclasses import dataclass, field

from music.domain.session_fsm import (
    MusicSessionPhase,
    PassiveResultsPhase,
    PassiveSessionState,
)


@dataclass
class MusicSearchSession:
    """Tracks one cancellable music-search flow for a chat."""

    session_id: int
    cancel_event: threading.Event
    trace_id: str = "-"
    clues: list[str] = field(default_factory=list)
    candidates: list[dict] = field(default_factory=list)
    audio_results: list[dict] = field(default_factory=list)
    phase: MusicSessionPhase = MusicSessionPhase.LYRICS_SEARCHING
    attempt_token: int = 0
    ui_generation: int = 0
    last_activity: float = field(default_factory=time.monotonic)
    started_at: float = field(default_factory=time.perf_counter)
    status_message_id: int | None = None
    results_message_id: int | None = None
    completed_audio_message_id: int | None = None
    ui_message_ids: set[int] = field(default_factory=set)
    # Session-local download circuit breaker; new searches still query every provider.
    unavailable_sources: set[str] = field(default_factory=set)
    ui_lock: threading.RLock = field(default_factory=threading.RLock, repr=False)
    upload_in_progress: bool = False
    upload_delivery_confirmed: bool = False
    download_attempts: int = 0
    search_metric_recorded: bool = False
    guard_user_id: int | None = None
    guard_owner: str | None = None
    owner_id: int | None = None
    mode: str = "search"
    lyric_query: bool = False
    allow_long_duration: bool = False
    rejected_track_ids: set[str] = field(default_factory=set)
    rejected_tracks: set[tuple[str, str]] = field(default_factory=set)
    awaiting_clue_expires_at: float | None = None
    upload_lock: threading.Lock = field(default_factory=threading.Lock, repr=False)

    @property
    def passive_state(self) -> PassiveSessionState | None:
        """Expose completed audio results as passive, non-routing session state."""
        if self.phase in {
            MusicSessionPhase.AUDIO_CANDIDATES,
            MusicSessionPhase.COMPLETED,
        }:
            return PassiveSessionState.PASSIVE_RESULTS
        return None

    @property
    def passive_results_phase(self) -> PassiveResultsPhase | None:
        """Return the passive result phase without changing the session lifecycle."""
        if self.phase == MusicSessionPhase.AUDIO_CANDIDATES:
            return PassiveResultsPhase.AUDIO_CANDIDATES
        if self.phase == MusicSessionPhase.COMPLETED:
            return PassiveResultsPhase.COMPLETED
        return None

    def __setattr__(self, name: str, value) -> None:
        """Keep legacy string assignments compatible while storing typed phases."""
        if name == "phase" and not isinstance(value, MusicSessionPhase):
            value = MusicSessionPhase(value)
        super().__setattr__(name, value)
