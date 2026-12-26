import logging
import threading
from types import SimpleNamespace
from unittest.mock import Mock

from music.presentation.telegram.music_lyrics_callback import (
    MusicLyricsCallbackMixin,
)
from music.presentation.telegram.session import MusicSearchSession


class _Router(MusicLyricsCallbackMixin):
    def __init__(self, session):
        self._bot = object()
        self._safe_answer_callback_query = Mock()
        self._current_session = Mock(return_value=session)
        self._is_current = Mock(return_value=True)
        self._run_audio_lyrics_search = Mock(return_value=True)
        self._record_user_callback = Mock()
        self._logger = logging.getLogger("test.music.lyrics.callback")


def test_completed_audio_lyrics_callback_accepts_missing_artist():
    session = MusicSearchSession(
        session_id=17,
        cancel_event=threading.Event(),
        owner_id=42,
        phase="completed",
    )
    session.completed_audio_message_id = 900
    session.candidates = [
        {"id": "youtube-track-17", "artist": None, "title": "Song Title"}
    ]
    router = _Router(session)
    call = SimpleNamespace(
        id="callback-1",
        message=SimpleNamespace(message_id=900),
    )

    router._handle_audio_lyrics(
        call,
        "audio:lyrics:17:42",
        chat_id=100,
        actor_id=42,
    )

    router._run_audio_lyrics_search.assert_called_once_with(
        100,
        42,
        session,
        session.candidates[0],
    )
    router._record_user_callback.assert_called_once_with(call)
    router._safe_answer_callback_query.assert_called_once()
