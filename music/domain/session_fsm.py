"""Domain state machine for Telegram music sessions."""

from __future__ import annotations

from enum import StrEnum


class MusicSessionPhase(StrEnum):
    """Stable lifecycle phases for music interaction sessions."""

    INIT = "init"
    MODE_PROMPT = "mode_prompt"
    LYRICS_SEARCHING = "lyrics_search"
    LYRICS_CANDIDATES = "lyrics_candidates"
    LYRICS_CANDIDATE_SELECTED = "lyrics_candidate_selected"
    SONG_CANDIDATES = "song_candidates"
    SONG_CANDIDATE_SELECTING = "song_candidate_selecting"
    AUDIO_SEARCHING = "audio_search"
    AUDIO_CANDIDATES = "audio_candidates"
    DOWNLOAD_QUEUED = "download_queued"
    DOWNLOADING = "downloading"
    UPLOADING = "uploading"
    FINALIZING = "finalizing"
    COMPLETED = "completed"
    AWAITING_CLUE = "awaiting_clue"
    POPULAR_AWAITING_ARTIST = "popular_awaiting_artist"
    POPULAR_FETCHING = "popular_fetching"
    POPULAR_LIST = "popular_list"
    POPULAR_SELECTING = "popular_selecting"
    CANCELLED = "cancelled"
    EXPIRED = "expired"


class ActiveInputState(StrEnum):
    """Explicit text-routing state, independent from background session lifecycle."""

    IDLE = "idle"
    AWAITING_MUSIC_SEARCH = "search"
    AWAITING_MUSIC_CLUE = "clue"
    AWAITING_LYRICS_INPUT = "lyrics"
    AWAITING_POPULAR_ARTIST = "popular"


class PassiveSessionState(StrEnum):
    """Background session state that never claims arbitrary incoming text."""

    PASSIVE_RESULTS = "passive_results"


class PassiveResultsPhase(StrEnum):
    """Read-only lifecycle labels exposed by passive result sessions."""

    AUDIO_CANDIDATES = "audio_candidates"
    COMPLETED = "completed"


class InvalidTransitionError(ValueError):
    """Raised when a session phase transition violates the domain FSM."""


_TERMINAL = frozenset(
    {
        MusicSessionPhase.COMPLETED,
        MusicSessionPhase.CANCELLED,
        MusicSessionPhase.EXPIRED,
    }
)
_SEARCHING = frozenset(
    {
        MusicSessionPhase.INIT,
        MusicSessionPhase.MODE_PROMPT,
        MusicSessionPhase.LYRICS_SEARCHING,
        MusicSessionPhase.AUDIO_SEARCHING,
        MusicSessionPhase.POPULAR_AWAITING_ARTIST,
        MusicSessionPhase.POPULAR_FETCHING,
    }
)

ALLOWED_TRANSITIONS: dict[MusicSessionPhase, frozenset[MusicSessionPhase]] = {
    MusicSessionPhase.INIT: frozenset(
        {
            MusicSessionPhase.MODE_PROMPT,
            MusicSessionPhase.LYRICS_SEARCHING,
            MusicSessionPhase.POPULAR_AWAITING_ARTIST,
            MusicSessionPhase.CANCELLED,
            MusicSessionPhase.EXPIRED,
        }
    ),
    MusicSessionPhase.MODE_PROMPT: frozenset(
        {
            MusicSessionPhase.LYRICS_SEARCHING,
            MusicSessionPhase.POPULAR_AWAITING_ARTIST,
            MusicSessionPhase.CANCELLED,
            MusicSessionPhase.EXPIRED,
        }
    ),
    MusicSessionPhase.LYRICS_SEARCHING: frozenset(
        {
            MusicSessionPhase.LYRICS_CANDIDATES,
            MusicSessionPhase.AUDIO_CANDIDATES,
            MusicSessionPhase.SONG_CANDIDATES,
            MusicSessionPhase.COMPLETED,
            MusicSessionPhase.AUDIO_SEARCHING,
            MusicSessionPhase.AWAITING_CLUE,
            MusicSessionPhase.CANCELLED,
            MusicSessionPhase.EXPIRED,
        }
    ),
    MusicSessionPhase.LYRICS_CANDIDATES: frozenset(
        {
            MusicSessionPhase.LYRICS_CANDIDATE_SELECTED,
            MusicSessionPhase.SONG_CANDIDATES,
            MusicSessionPhase.AUDIO_SEARCHING,
            MusicSessionPhase.COMPLETED,
            MusicSessionPhase.CANCELLED,
            MusicSessionPhase.EXPIRED,
        }
    ),
    MusicSessionPhase.LYRICS_CANDIDATE_SELECTED: frozenset(
        {
            MusicSessionPhase.LYRICS_CANDIDATES,
            MusicSessionPhase.COMPLETED,
            MusicSessionPhase.CANCELLED,
            MusicSessionPhase.EXPIRED,
        }
    ),
    MusicSessionPhase.SONG_CANDIDATES: frozenset(
        {
            MusicSessionPhase.SONG_CANDIDATE_SELECTING,
            MusicSessionPhase.AUDIO_SEARCHING,
            MusicSessionPhase.LYRICS_SEARCHING,
            MusicSessionPhase.CANCELLED,
            MusicSessionPhase.EXPIRED,
        }
    ),
    MusicSessionPhase.SONG_CANDIDATE_SELECTING: frozenset(
        {
            MusicSessionPhase.AUDIO_SEARCHING,
            MusicSessionPhase.LYRICS_SEARCHING,
            MusicSessionPhase.SONG_CANDIDATES,
            MusicSessionPhase.CANCELLED,
            MusicSessionPhase.EXPIRED,
        }
    ),
    MusicSessionPhase.AUDIO_SEARCHING: frozenset(
        {
            MusicSessionPhase.AUDIO_CANDIDATES,
            MusicSessionPhase.AWAITING_CLUE,
            MusicSessionPhase.FINALIZING,
            MusicSessionPhase.COMPLETED,
            MusicSessionPhase.CANCELLED,
            MusicSessionPhase.EXPIRED,
        }
    ),
    MusicSessionPhase.FINALIZING: frozenset(
        {
            MusicSessionPhase.AUDIO_CANDIDATES,
            MusicSessionPhase.AWAITING_CLUE,
            MusicSessionPhase.COMPLETED,
            MusicSessionPhase.CANCELLED,
            MusicSessionPhase.EXPIRED,
        }
    ),
    MusicSessionPhase.AUDIO_CANDIDATES: frozenset(
        {
            MusicSessionPhase.DOWNLOAD_QUEUED,
            MusicSessionPhase.LYRICS_SEARCHING,
            MusicSessionPhase.DOWNLOADING,
            MusicSessionPhase.AUDIO_SEARCHING,
            MusicSessionPhase.AWAITING_CLUE,
            MusicSessionPhase.CANCELLED,
            MusicSessionPhase.EXPIRED,
        }
    ),
    MusicSessionPhase.DOWNLOAD_QUEUED: frozenset(
        {
            MusicSessionPhase.DOWNLOADING,
            MusicSessionPhase.AUDIO_CANDIDATES,
            MusicSessionPhase.CANCELLED,
            MusicSessionPhase.EXPIRED,
        }
    ),
    MusicSessionPhase.DOWNLOADING: frozenset(
        {
            MusicSessionPhase.UPLOADING,
            MusicSessionPhase.AUDIO_CANDIDATES,
            MusicSessionPhase.AWAITING_CLUE,
            MusicSessionPhase.COMPLETED,
            MusicSessionPhase.CANCELLED,
            MusicSessionPhase.EXPIRED,
        }
    ),
    MusicSessionPhase.UPLOADING: frozenset(
        {
            MusicSessionPhase.COMPLETED,
            MusicSessionPhase.AUDIO_CANDIDATES,
            MusicSessionPhase.AWAITING_CLUE,
            MusicSessionPhase.CANCELLED,
            MusicSessionPhase.EXPIRED,
        }
    ),
    MusicSessionPhase.AWAITING_CLUE: frozenset(
        {
            MusicSessionPhase.LYRICS_SEARCHING,
            MusicSessionPhase.AUDIO_SEARCHING,
            MusicSessionPhase.COMPLETED,
            MusicSessionPhase.CANCELLED,
            MusicSessionPhase.EXPIRED,
        }
    ),
    MusicSessionPhase.POPULAR_AWAITING_ARTIST: frozenset(
        {
            MusicSessionPhase.POPULAR_FETCHING,
            MusicSessionPhase.CANCELLED,
            MusicSessionPhase.EXPIRED,
        }
    ),
    MusicSessionPhase.POPULAR_FETCHING: frozenset(
        {
            MusicSessionPhase.POPULAR_LIST,
            MusicSessionPhase.POPULAR_AWAITING_ARTIST,
            MusicSessionPhase.CANCELLED,
            MusicSessionPhase.EXPIRED,
        }
    ),
    MusicSessionPhase.POPULAR_LIST: frozenset(
        {
            MusicSessionPhase.POPULAR_SELECTING,
            MusicSessionPhase.POPULAR_AWAITING_ARTIST,
            MusicSessionPhase.CANCELLED,
            MusicSessionPhase.EXPIRED,
        }
    ),
    MusicSessionPhase.POPULAR_SELECTING: frozenset(
        {
            MusicSessionPhase.AUDIO_SEARCHING,
            MusicSessionPhase.POPULAR_LIST,
            MusicSessionPhase.CANCELLED,
            MusicSessionPhase.EXPIRED,
        }
    ),
    MusicSessionPhase.COMPLETED: frozenset(
        {
            MusicSessionPhase.AWAITING_CLUE,
            MusicSessionPhase.LYRICS_SEARCHING,
            MusicSessionPhase.POPULAR_AWAITING_ARTIST,
            MusicSessionPhase.CANCELLED,
            MusicSessionPhase.EXPIRED,
        }
    ),
    MusicSessionPhase.CANCELLED: frozenset(),
    MusicSessionPhase.EXPIRED: frozenset(),
}


def validate_transition(
    current: MusicSessionPhase | str,
    target: MusicSessionPhase | str,
) -> tuple[MusicSessionPhase, MusicSessionPhase]:
    """Validate and normalize a phase transition."""
    try:
        source = MusicSessionPhase(current)
        destination = MusicSessionPhase(target)
    except ValueError as exc:
        raise InvalidTransitionError(f"Unknown music session phase: {exc}") from exc
    if source == destination:
        return source, destination
    if destination not in ALLOWED_TRANSITIONS.get(source, frozenset()):
        raise InvalidTransitionError(
            f"Transition {source.value} -> {destination.value} is not allowed"
        )
    return source, destination
