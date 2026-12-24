import logging
import threading
from types import SimpleNamespace

from music.presentation.telegram.music_lyrics_presenter import MusicLyricsPresenter
from music.presentation.telegram.session import MusicSearchSession


class FakeLyricsService:
    @staticmethod
    def _plain_lyrics(record):
        return record.get("plainLyrics", "")


class FakeAIService:
    def __init__(self):
        self.remembered = []

    def remember_song(self, chat_id, song, *, actor_id):
        self.remembered.append((chat_id, song, actor_id))


def test_lyrics_presenter_stores_pages_and_completes_session():
    ai = FakeAIService()
    stored = []
    shown = []
    events = []
    pending = {(100, 42): "lyrics"}
    session = MusicSearchSession(
        session_id=40,
        cancel_event=threading.Event(),
        owner_id=42,
    )
    presenter = MusicLyricsPresenter(
        bot=SimpleNamespace(send_message=lambda *_args, **_kwargs: None),
        lyrics_service=FakeLyricsService(),
        split_lyrics_pages=lambda _text: ["first page", "second page"],
        log_lyrics_event=lambda *args, **kwargs: events.append((args, kwargs)),
        music_pending=pending,
        store_lyrics_state=lambda *args, **kwargs: stored.append((args, kwargs)),
        show_lyrics_page=lambda *args, **kwargs: shown.append((args, kwargs)),
        ai_service=ai,
        logger=logging.getLogger("test.music.lyrics.presenter"),
    )

    delivered = presenter.deliver_lyrics_record(
        100,
        42,
        (100, 42),
        session,
        {
            "id": "track-2",
            "artistName": "Artist",
            "trackName": "Track",
            "plainLyrics": "first page and second page",
        },
        "lyrics",
    )

    assert delivered is True
    assert session.phase == "completed"
    assert session.candidates[0]["id"] == "track-2"
    assert (100, 42) not in pending
    assert len(stored) == 1
    assert len(shown) == 1
    assert ai.remembered[0][2] == 42
    assert events[-1][0][2] == "lyrics_lookup"


def test_lyrics_presenter_does_not_publish_after_session_cancellation():
    stored = []
    shown = []
    session = MusicSearchSession(
        session_id=41,
        cancel_event=threading.Event(),
        owner_id=42,
    )
    session.cancel_event.set()
    presenter = MusicLyricsPresenter(
        bot=SimpleNamespace(send_message=lambda *_args, **_kwargs: None),
        lyrics_service=FakeLyricsService(),
        split_lyrics_pages=lambda _text: ["lyrics"],
        log_lyrics_event=lambda *_args, **_kwargs: None,
        music_pending={},
        store_lyrics_state=lambda *args, **kwargs: stored.append((args, kwargs)),
        show_lyrics_page=lambda *args, **kwargs: shown.append((args, kwargs)),
        ai_service=FakeAIService(),
        logger=logging.getLogger("test.music.lyrics.presenter"),
    )

    delivered = presenter.deliver_lyrics_record(
        100,
        42,
        (100, 42),
        session,
        {
            "id": "track-3",
            "artistName": "Artist",
            "trackName": "Track",
            "plainLyrics": "lyrics",
        },
        "lyrics",
    )

    assert delivered is False
    assert stored == []
    assert shown == []


def test_lyrics_presenter_treats_no_usable_lyrics_message_as_handled():
    sent = []
    session = MusicSearchSession(
        session_id=42,
        cancel_event=threading.Event(),
        owner_id=42,
    )
    presenter = MusicLyricsPresenter(
        bot=SimpleNamespace(
            send_message=lambda *args, **kwargs: sent.append((args, kwargs))
        ),
        lyrics_service=FakeLyricsService(),
        split_lyrics_pages=lambda _text: [],
        log_lyrics_event=lambda *_args, **_kwargs: None,
        music_pending={},
        store_lyrics_state=lambda *_args, **_kwargs: None,
        show_lyrics_page=lambda *_args, **_kwargs: None,
        ai_service=FakeAIService(),
        logger=logging.getLogger("test.music.lyrics.presenter"),
    )

    handled = presenter.deliver_lyrics_record(
        100,
        42,
        (100, 42),
        session,
        {"id": "track-4", "artistName": "Artist", "trackName": "Track"},
        "lyrics",
    )

    assert handled is True
    assert session.phase == "completed"
    assert len(sent) == 1
