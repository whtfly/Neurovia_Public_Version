import pytest

from music.domain.session_fsm import (
    InvalidTransitionError,
    MusicSessionPhase,
    validate_transition,
)


@pytest.mark.parametrize(
    ("source", "target"),
    [
        (MusicSessionPhase.LYRICS_SEARCHING, MusicSessionPhase.AUDIO_SEARCHING),
        (
            MusicSessionPhase.LYRICS_CANDIDATES,
            MusicSessionPhase.LYRICS_CANDIDATE_SELECTED,
        ),
        (MusicSessionPhase.AUDIO_SEARCHING, MusicSessionPhase.FINALIZING),
        (MusicSessionPhase.AUDIO_SEARCHING, MusicSessionPhase.AUDIO_CANDIDATES),
        (MusicSessionPhase.AUDIO_CANDIDATES, MusicSessionPhase.DOWNLOAD_QUEUED),
        (MusicSessionPhase.AUDIO_CANDIDATES, MusicSessionPhase.LYRICS_SEARCHING),
        (MusicSessionPhase.LYRICS_SEARCHING, MusicSessionPhase.AUDIO_CANDIDATES),
        (MusicSessionPhase.DOWNLOAD_QUEUED, MusicSessionPhase.DOWNLOADING),
        (MusicSessionPhase.DOWNLOADING, MusicSessionPhase.UPLOADING),
        (MusicSessionPhase.UPLOADING, MusicSessionPhase.COMPLETED),
        (MusicSessionPhase.POPULAR_AWAITING_ARTIST, MusicSessionPhase.POPULAR_FETCHING),
        (MusicSessionPhase.POPULAR_FETCHING, MusicSessionPhase.POPULAR_LIST),
        (MusicSessionPhase.POPULAR_FETCHING, MusicSessionPhase.CANCELLED),
        (MusicSessionPhase.POPULAR_LIST, MusicSessionPhase.POPULAR_AWAITING_ARTIST),
        (MusicSessionPhase.POPULAR_LIST, MusicSessionPhase.CANCELLED),
        (MusicSessionPhase.POPULAR_SELECTING, MusicSessionPhase.POPULAR_LIST),
        (MusicSessionPhase.POPULAR_SELECTING, MusicSessionPhase.CANCELLED),
    ],
)
def test_allowed_session_transitions(source, target):
    assert validate_transition(source, target) == (source, target)


@pytest.mark.parametrize(
    ("source", "target"),
    [
        (MusicSessionPhase.AUDIO_CANDIDATES, MusicSessionPhase.UPLOADING),
        (MusicSessionPhase.DOWNLOAD_QUEUED, MusicSessionPhase.COMPLETED),
        (MusicSessionPhase.CANCELLED, MusicSessionPhase.LYRICS_SEARCHING),
        (MusicSessionPhase.EXPIRED, MusicSessionPhase.AUDIO_CANDIDATES),
        (MusicSessionPhase.POPULAR_LIST, MusicSessionPhase.UPLOADING),
    ],
)
def test_forbidden_session_transitions_raise(source, target):
    with pytest.raises(InvalidTransitionError):
        validate_transition(source, target)


def test_phase_values_remain_compatible_with_legacy_strings():
    assert MusicSessionPhase.AUDIO_CANDIDATES == "audio_candidates"
    assert "AUDIO_SEARCH" not in MusicSessionPhase.__members__
