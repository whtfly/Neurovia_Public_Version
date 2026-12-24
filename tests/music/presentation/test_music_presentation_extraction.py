"""Regression tests for the direct music presentation module boundaries."""

from music.domain import identity as music_identity
from music.presentation.telegram import music_handlers, session


def test_music_handler_uses_canonical_session_type():
    assert music_handlers.MusicSearchSession is session.MusicSearchSession


def test_music_handler_uses_canonical_track_identity_helpers():
    assert music_handlers._normalise_track_identity is music_identity._normalise_track_identity
