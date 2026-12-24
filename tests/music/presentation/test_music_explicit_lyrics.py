import logging
import threading

from music.presentation.telegram.music_explicit_lyrics import (
    MusicExplicitLyricsWorkflow,
)
from music.presentation.telegram.session import MusicSearchSession


class FakeLyricsService:
    def __init__(self):
        self.received_cancel_event = None

    def find_lyrics_record(self, query, *, cancel_event=None, require_lyrics=False):
        self.received_cancel_event = cancel_event
        assert require_lyrics is True
        return {"id": "track-1", "artistName": "Artist", "trackName": "Track"}


def test_explicit_lyrics_search_delivers_matching_record_without_audio_search():
    service = FakeLyricsService()
    session = MusicSearchSession(
        session_id=30,
        cancel_event=threading.Event(),
        owner_id=42,
        mode="lyrics",
    )
    delivered = []
    cleared = []

    workflow = MusicExplicitLyricsWorkflow(
        lyrics_service=service,
        session_key=lambda chat_id, actor_id: (chat_id, actor_id or 0),
        set_session_id=lambda _session_id: None,
        is_current=lambda _chat_id, current: current is session,
        normalise_track_identity=lambda artist, title: (str(artist), str(title)),
        deliver_lyrics_record=lambda *args, **kwargs: (
            delivered.append((args, kwargs)) or True
        ),
        find_genius_lyric_candidates=lambda *_args: [],
        types_module=object(),
        send_session_message=lambda *_args, **_kwargs: None,
        log_lyrics_event=lambda *_args, **_kwargs: None,
        clear_search_status=lambda *args: cleared.append(args),
        start_music_worker=lambda target, **_kwargs: target() or True,
        logger=logging.getLogger("test.music.explicit_lyrics"),
    )

    workflow.run_explicit_lyrics_search(100, session, "Track")

    assert service.received_cancel_event is session.cancel_event
    assert len(delivered) == 1
    assert delivered[0][0][4]["id"] == "track-1"
    assert cleared == [(100, session)]


def test_ambiguous_not_found_delivery_does_not_send_generic_second_message():
    class MissingLyricsService:
        def find_lyrics_record(self, *_args, **_kwargs):
            return None

        def find_lyrics_candidates(self, *_args, **_kwargs):
            return []

    session = MusicSearchSession(
        session_id=31,
        cancel_event=threading.Event(),
        owner_id=42,
        mode="lyrics",
    )
    send_calls = []
    cleared = []

    def ambiguous_send(*args, **_kwargs):
        send_calls.append(args)
        raise TimeoutError("Telegram delivery is ambiguous")

    workflow = MusicExplicitLyricsWorkflow(
        lyrics_service=MissingLyricsService(),
        session_key=lambda chat_id, actor_id: (chat_id, actor_id or 0),
        set_session_id=lambda _session_id: None,
        is_current=lambda _chat_id, current: current is session,
        normalise_track_identity=lambda artist, title: (str(artist), str(title)),
        deliver_lyrics_record=lambda *_args, **_kwargs: False,
        find_genius_lyric_candidates=lambda *_args: [],
        types_module=object(),
        send_session_message=ambiguous_send,
        log_lyrics_event=lambda *_args, **_kwargs: None,
        clear_search_status=lambda chat_id, current: cleared.append((chat_id, current)),
        start_music_worker=lambda target, **_kwargs: target() or True,
        logger=logging.getLogger("test.music.explicit_lyrics"),
    )

    workflow.run_explicit_lyrics_search(100, session, "Unknown Song")

    assert len(send_calls) == 1
    assert session.phase == "completed"
    assert cleared == [(100, session)]

def test_explicit_lyrics_search_falls_back_to_verified_genius_candidates():
    class EmptyLyricsService:
        def find_lyrics_record(self, *_args, **_kwargs):
            return None

        def find_lyrics_candidates(self, *_args, **_kwargs):
            return []

    session = MusicSearchSession(
        session_id=32,
        cancel_event=threading.Event(),
        owner_id=42,
        mode="lyrics",
    )
    fallback_calls = []
    delivered = []
    record = {
        "id": "genius-track-1",
        "artistName": "Artist",
        "trackName": "Track",
        "_match_score": 0.91,
    }

    def genius_fallback(query, current):
        fallback_calls.append((query, current))
        return [("Artist", "Track", "GENIUS", record)]

    workflow = MusicExplicitLyricsWorkflow(
        lyrics_service=EmptyLyricsService(),
        session_key=lambda chat_id, actor_id: (chat_id, actor_id or 0),
        set_session_id=lambda _session_id: None,
        is_current=lambda _chat_id, current: current is session,
        normalise_track_identity=lambda artist, title: (str(artist), str(title)),
        deliver_lyrics_record=lambda *args, **kwargs: (
            delivered.append((args, kwargs)) or True
        ),
        find_genius_lyric_candidates=genius_fallback,
        types_module=object(),
        send_session_message=lambda *_args, **_kwargs: None,
        log_lyrics_event=lambda *_args, **_kwargs: None,
        clear_search_status=lambda *_args: None,
        start_music_worker=lambda target, **_kwargs: target() or True,
        logger=logging.getLogger("test.music.explicit_lyrics"),
    )

    workflow.run_explicit_lyrics_search(100, session, "Track Artist")

    assert fallback_calls == [("Track Artist", session)]
    assert len(delivered) == 1
    assert delivered[0][0][4] is record

