import logging
import threading
from types import SimpleNamespace

from music.presentation.telegram.music_lyrics_callback import (
    MusicLyricsCallbackMixin,
)
from music.presentation.telegram.music_song_candidate_callback import (
    MusicSongCandidateCallbackMixin,
)
from music.presentation.telegram.session import MusicSearchSession
from music.presentation.telegram.session_store import SessionStore


class _LyricsRouter(MusicLyricsCallbackMixin):
    def __init__(self, session, *, delivery_result=False):
        self._bot = SimpleNamespace(send_message=lambda *_args, **_kwargs: None)
        self._current_session = lambda *_args, **kwargs: (
            session if kwargs.get("actor_id") == session.owner_id else None
        )
        self._sessions = {(100, 42): session}
        self._sessions_lock = threading.RLock()
        self._session_storage_key = lambda chat_id, current: (
            chat_id,
            current.owner_id,
        )
        self._safe_answer_callback_query = lambda *_args, **_kwargs: None
        self._record_user_callback = lambda *_args, **_kwargs: None
        self._deliver_lyrics_record = lambda *_args, **_kwargs: delivery_result
        self._log_lyrics_event = lambda *_args, **_kwargs: None
        self._logger = logging.getLogger("test.music.lyrics.callback")
        self.lyrics_pages = ["first page", "second page"]
        self.shown_pages = []
        self.stale_callbacks = []
        self._restore_lyrics_track = lambda _scope_key, _track_id: self.lyrics_pages
        self._get_active_lyrics_track = lambda _scope_key: None
        self._show_lyrics_page = lambda *args: self.shown_pages.append(args)
        self._handle_stale_lyrics_callback = lambda *args: self.stale_callbacks.append(
            args
        )
        self._get_trace_id = lambda: "test-trace"


def test_lyrics_candidate_delivery_failure_restores_selection_state():
    session = MusicSearchSession(
        session_id=7,
        cancel_event=threading.Event(),
        owner_id=42,
        phase="lyrics_candidates",
        results_message_id=123,
        candidates=[
            {
                "artist": "Artist",
                "title": "Track",
                "record": {"id": "g123", "plainLyrics": ""},
            }
        ],
    )
    router = _LyricsRouter(session, delivery_result=False)
    call = SimpleNamespace(
        id="callback",
        message=SimpleNamespace(message_id=123),
    )

    router._handle_lyrics_candidate(
        call,
        "lyrics:candidate:7:0:0:42",
        100,
        42,
        (100, 42),
    )

    assert session.phase == "lyrics_candidates"


def test_lyrics_candidate_callback_rejects_stale_message():
    session = MusicSearchSession(
        session_id=7,
        cancel_event=threading.Event(),
        owner_id=42,
        phase="lyrics_candidates",
        results_message_id=123,
        candidates=[
            {
                "artist": "Artist",
                "title": "Track",
                "record": {"id": "g123", "plainLyrics": "lyrics"},
            }
        ],
    )
    router = _LyricsRouter(session, delivery_result=True)
    call = SimpleNamespace(
        id="callback",
        message=SimpleNamespace(message_id=124),
    )

    router._handle_lyrics_candidate(
        call,
        "lyrics:candidate:7:0:0:42",
        100,
        42,
        (100, 42),
    )

    assert session.phase == "lyrics_candidates"


class _SongRouter(MusicSongCandidateCallbackMixin):
    def __init__(self, session):
        self._bot = SimpleNamespace(
            send_message=lambda *_args, **_kwargs: None,
        )
        self._current_session = lambda *_args, **_kwargs: session
        self._sessions = {(100, 42): session}
        self._sessions_lock = threading.RLock()
        self._session_storage_key = lambda chat_id, current: (
            chat_id,
            current.owner_id,
        )
        self._session_store = SessionStore(
            session_key=lambda chat_id, actor_id: (chat_id, actor_id)
        )
        self._session_store.sessions = self._sessions
        self._session_store.lock = self._sessions_lock
        self._safe_answer_callback_query = lambda *_args, **_kwargs: None
        self._record_user_callback = lambda *_args, **_kwargs: None
        self._acquire_music_request = lambda *_args, **_kwargs: (
            None,
            True,
        )
        self._is_current = lambda _chat_id, current: current is session
        self._clean_provider_query_part = lambda value: str(value)
        self._ai_service = SimpleNamespace(remember_song=lambda *_args, **_kwargs: None)
        self._search_audio = lambda *_args, **_kwargs: None
        self._release_unowned_session_guard = lambda _session: None
        self._logger = logging.getLogger("test.music.song.callback")


def test_song_candidate_callback_rejects_stale_message():
    session = MusicSearchSession(
        session_id=7,
        cancel_event=threading.Event(),
        owner_id=42,
        phase="song_candidates",
        results_message_id=123,
        candidates=[{"artist": "Artist", "title": "Track"}],
    )
    router = _SongRouter(session)
    call = SimpleNamespace(
        id="callback",
        data="song:7:0:0",
        message=SimpleNamespace(
            message_id=124,
            chat=SimpleNamespace(id=100),
        ),
        from_user=SimpleNamespace(id=42),
    )

    router.handle_song_candidate(call)

    assert session.phase == "song_candidates"


def test_lyrics_candidate_callback_rejects_foreign_owner():
    session = MusicSearchSession(
        session_id=7,
        cancel_event=threading.Event(),
        owner_id=42,
        phase="lyrics_candidates",
        results_message_id=123,
        candidates=[
            {
                "artist": "Artist",
                "title": "Track",
                "record": {"id": "g123", "plainLyrics": "lyrics"},
            }
        ],
    )
    router = _LyricsRouter(session, delivery_result=True)
    call = SimpleNamespace(
        id="foreign-owner",
        message=SimpleNamespace(message_id=123),
    )

    router._handle_lyrics_candidate(
        call,
        "lyrics:candidate:7:0:0:99",
        100,
        99,
        (100, 99),
    )

    assert session.phase == "lyrics_candidates"


def test_lyrics_page_callback_restores_requested_page_for_owner():
    session = MusicSearchSession(
        session_id=8,
        cancel_event=threading.Event(),
        owner_id=42,
        phase="completed",
    )
    router = _LyricsRouter(session)
    call = SimpleNamespace(
        id="lyrics-page",
        message=SimpleNamespace(message_id=321),
    )

    router._handle_lyrics_page(
        call,
        "lyrics:page:track-1:1:42",
        100,
        42,
        (100, 42),
        321,
        "lyrics_page",
    )

    assert router.shown_pages == [(100, (100, 42), "track-1", 1, 321)]
    assert router.stale_callbacks == []


def test_lyrics_continue_callback_advances_to_next_page():
    session = MusicSearchSession(
        session_id=10,
        cancel_event=threading.Event(),
        owner_id=42,
        phase="completed",
    )
    router = _LyricsRouter(session)
    call = SimpleNamespace(
        id="lyrics-continue",
        message=SimpleNamespace(message_id=777),
    )

    router._handle_lyrics_continue(
        call,
        "lyrics:continue:track-3:0:42",
        100,
        42,
        (100, 42),
        777,
        "lyrics_page",
    )

    assert router.shown_pages == [(100, (100, 42), "track-3", 1, 777)]
    assert router.stale_callbacks == []


def test_lyrics_continue_callback_does_not_advance_past_last_page():
    session = MusicSearchSession(
        session_id=11,
        cancel_event=threading.Event(),
        owner_id=42,
        phase="completed",
    )
    router = _LyricsRouter(session)
    call = SimpleNamespace(
        id="lyrics-continue-end",
        message=SimpleNamespace(message_id=778),
    )

    router._handle_lyrics_continue(
        call,
        "lyrics:continue:track-4:1:42",
        100,
        42,
        (100, 42),
        778,
        "lyrics_page",
    )

    assert router.shown_pages == []
    assert router.stale_callbacks == []


def test_lyrics_page_callback_rejects_foreign_owner():
    session = MusicSearchSession(
        session_id=12,
        cancel_event=threading.Event(),
        owner_id=42,
        phase="completed",
    )
    router = _LyricsRouter(session)
    call = SimpleNamespace(
        id="foreign-page-owner",
        message=SimpleNamespace(message_id=888),
    )

    router._handle_lyrics_page(
        call,
        "lyrics:page:track-5:0:42",
        100,
        99,
        (100, 99),
        888,
        "lyrics_page",
    )

    assert router.shown_pages == []
    assert router.stale_callbacks == []


def test_lyrics_page_callback_marks_missing_cache_as_stale():
    session = MusicSearchSession(
        session_id=13,
        cancel_event=threading.Event(),
        owner_id=42,
        phase="completed",
    )
    router = _LyricsRouter(session)
    router.lyrics_pages = []
    call = SimpleNamespace(
        id="missing-lyrics-page",
        message=SimpleNamespace(message_id=889),
    )

    router._handle_lyrics_page(
        call,
        "lyrics:page:track-6:0:42",
        100,
        42,
        (100, 42),
        889,
        "lyrics_page",
    )

    assert router.shown_pages == []
    assert router.stale_callbacks == [(call, 100, "track-6")]


def test_lyrics_candidate_ambiguous_delivery_does_not_send_generic_message():
    session = MusicSearchSession(
        session_id=8,
        cancel_event=threading.Event(),
        owner_id=42,
        phase="lyrics_candidates",
        results_message_id=123,
        candidates=[
            {
                "artist": "Artist",
                "title": "Track",
                "record": {"id": "g123", "plainLyrics": "lyrics"},
            }
        ],
    )
    router = _LyricsRouter(session)
    sent = []
    router._bot.send_message = lambda *args, **kwargs: sent.append((args, kwargs))

    def ambiguous_delivery(*_args, **_kwargs):
        raise TimeoutError("Telegram delivery is ambiguous")

    router._deliver_lyrics_record = ambiguous_delivery
    call = SimpleNamespace(
        id="callback",
        message=SimpleNamespace(message_id=123),
    )

    router._handle_lyrics_candidate(
        call,
        "lyrics:candidate:8:0:0:42",
        100,
        42,
        (100, 42),
    )

    assert session.phase == "lyrics_candidates"
    assert sent == []


def test_song_candidate_selection_replaces_keyboard_with_owned_status():
    session = MusicSearchSession(
        session_id=14,
        cancel_event=threading.Event(),
        owner_id=42,
        phase="song_candidates",
        results_message_id=123,
        candidates=[
            {"artist": "Artist One", "title": "Track One"},
            {"artist": "Artist Two", "title": "Track Two"},
        ],
    )
    router = _SongRouter(session)
    edits = []
    searches = []
    router._bot.edit_message_text = lambda *args, **kwargs: edits.append((args, kwargs))
    router._search_audio = lambda *args, **kwargs: (
        searches.append((args, kwargs)),
        setattr(session, "phase", "audio_search"),
    )

    call = SimpleNamespace(
        id="select-song",
        data="song:14:0:0",
        message=SimpleNamespace(
            message_id=123,
            chat=SimpleNamespace(id=100),
        ),
        from_user=SimpleNamespace(id=42),
    )

    router.handle_song_candidate(call)

    assert session.phase == "audio_search"
    assert session.results_message_id is None
    assert session.status_message_id == 123
    assert session.ui_message_ids == {123}
    assert edits[0][0][0] == "Ищу аудио: Artist One — Track One"
    assert edits[0][1]["reply_markup"] is None
    assert len(searches) == 1


def test_song_candidate_rollback_restores_full_candidate_list():
    session = MusicSearchSession(
        session_id=15,
        cancel_event=threading.Event(),
        owner_id=42,
        phase="song_candidates",
        results_message_id=124,
        candidates=[
            {"artist": "Artist One", "title": "Track One"},
            {"artist": "Artist Two", "title": "Track Two"},
        ],
    )
    router = _SongRouter(session)
    router._clean_provider_query_part = lambda _value: ""
    original = list(session.candidates)
    call = SimpleNamespace(
        id="select-song-empty-query",
        data="song:15:0:0",
        message=SimpleNamespace(
            message_id=124,
            chat=SimpleNamespace(id=100),
        ),
        from_user=SimpleNamespace(id=42),
    )

    router.handle_song_candidate(call)

    assert session.phase == "song_candidates"
    assert session.candidates == original


def test_song_candidate_callback_rejects_session_without_valid_owner():
    session = MusicSearchSession(
        session_id=16,
        cancel_event=threading.Event(),
        owner_id=None,
        phase="song_candidates",
        results_message_id=125,
        candidates=[{"artist": "Artist", "title": "Track"}],
    )
    router = _SongRouter(session)
    router._session_storage_key = lambda _chat_id, _current: (100, 42)
    searches = []
    router._search_audio = lambda *args, **kwargs: searches.append((args, kwargs))
    call = SimpleNamespace(
        id="anonymous-song-selection",
        data="song:16:0:0",
        message=SimpleNamespace(
            message_id=125,
            chat=SimpleNamespace(id=100),
        ),
        from_user=SimpleNamespace(id=42),
    )

    router.handle_song_candidate(call)

    assert session.phase == "song_candidates"
    assert searches == []


def test_song_candidate_callback_recording_failure_restores_selection():
    session = MusicSearchSession(
        session_id=17,
        cancel_event=threading.Event(),
        owner_id=42,
        phase="song_candidates",
        results_message_id=126,
        candidates=[
            {"artist": "Artist One", "title": "Track One"},
            {"artist": "Artist Two", "title": "Track Two"},
        ],
    )
    router = _SongRouter(session)

    def fail_recording(_call):
        raise RuntimeError("callback telemetry unavailable")

    router._record_user_callback = fail_recording
    original = list(session.candidates)
    call = SimpleNamespace(
        id="callback-record-failure",
        data="song:17:0:0",
        message=SimpleNamespace(
            message_id=126,
            chat=SimpleNamespace(id=100),
        ),
        from_user=SimpleNamespace(id=42),
    )

    try:
        router.handle_song_candidate(call)
    except RuntimeError as exc:
        assert str(exc) == "callback telemetry unavailable"
    else:
        raise AssertionError("callback telemetry failure was not propagated")

    assert session.phase == "song_candidates"
    assert session.candidates == original


def test_song_candidate_callback_rejects_stale_generation_after_ui_refresh():
    session = MusicSearchSession(
        session_id=18,
        cancel_event=threading.Event(),
        owner_id=42,
        phase="song_candidates",
        ui_generation=2,
        results_message_id=127,
        candidates=[{"artist": "Artist", "title": "Current track"}],
    )
    router = _SongRouter(session)
    searches = []
    router._search_audio = lambda *args, **kwargs: searches.append((args, kwargs))
    call = SimpleNamespace(
        id="stale-legacy-song",
        data="song:18:0:0",
        message=SimpleNamespace(
            message_id=127,
            chat=SimpleNamespace(id=100),
        ),
        from_user=SimpleNamespace(id=42),
    )

    router.handle_song_candidate(call)

    assert session.phase == "song_candidates"
    assert searches == []


def test_lyrics_candidate_callback_rejects_stale_generation_after_ui_refresh():
    session = MusicSearchSession(
        session_id=20,
        cancel_event=threading.Event(),
        owner_id=42,
        phase="lyrics_candidates",
        ui_generation=2,
        results_message_id=130,
        candidates=[
            {
                "artist": "Artist",
                "title": "Current track",
                "record": {"id": "g-current", "plainLyrics": "lyrics"},
            }
        ],
    )
    router = _LyricsRouter(session, delivery_result=True)
    call = SimpleNamespace(
        id="stale-legacy-lyrics",
        message=SimpleNamespace(message_id=130),
    )

    router._handle_lyrics_candidate(
        call,
        "lyrics:candidate:20:0:0:42",
        100,
        42,
        (100, 42),
    )

    assert session.phase == "lyrics_candidates"


def test_modern_lyrics_page_callback_accepts_older_message_for_same_owner():
    session = MusicSearchSession(
        session_id=21,
        cancel_event=threading.Event(),
        owner_id=42,
        phase="completed",
    )
    router = _LyricsRouter(session)
    call = SimpleNamespace(
        id="stale-modern-lyrics-page",
        message=SimpleNamespace(message_id=901),
    )

    router._handle_lyrics_page(
        call,
        "lyrics:page:track-7:1:42",
        100,
        42,
        (100, 42),
        900,
        "lyrics_page",
    )

    assert router.shown_pages == [(100, (100, 42), "track-7", 1, 901)]


def test_lyrics_continue_callback_rejects_stale_message():
    session = MusicSearchSession(
        session_id=22,
        cancel_event=threading.Event(),
        owner_id=42,
        phase="completed",
    )
    router = _LyricsRouter(session)
    call = SimpleNamespace(
        id="stale-lyrics-continue",
        message=SimpleNamespace(message_id=902),
    )

    router._handle_lyrics_continue(
        call,
        "lyrics:continue:track-8:0:42",
        100,
        42,
        (100, 42),
        901,
        "lyrics_page",
    )

    assert router.shown_pages == []


def test_lyrics_page_callback_rejects_track_that_is_no_longer_active():
    session = MusicSearchSession(
        session_id=23,
        cancel_event=threading.Event(),
        owner_id=42,
        phase="completed",
    )
    router = _LyricsRouter(session)
    router._get_active_lyrics_track = lambda _scope: "new-track"
    call = SimpleNamespace(
        id="old-track-page",
        message=SimpleNamespace(message_id=903),
    )

    router._handle_lyrics_page(
        call,
        "lyrics:page:old-track:1:42",
        100,
        42,
        (100, 42),
        903,
        "lyrics_page",
    )

    assert router.shown_pages == []
    assert router.stale_callbacks


def test_lyrics_continue_callback_rejects_track_that_is_no_longer_active():
    session = MusicSearchSession(
        session_id=24,
        cancel_event=threading.Event(),
        owner_id=42,
        phase="completed",
    )
    router = _LyricsRouter(session)
    router._get_active_lyrics_track = lambda _scope: "new-track"
    call = SimpleNamespace(
        id="old-track-continue",
        message=SimpleNamespace(message_id=904),
    )

    router._handle_lyrics_continue(
        call,
        "lyrics:continue:old-track:0:42",
        100,
        42,
        (100, 42),
        904,
        "lyrics_page",
    )

    assert router.shown_pages == []
    assert router.stale_callbacks
